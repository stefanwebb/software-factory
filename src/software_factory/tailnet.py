"""Share the page on this machine's Tailscale tailnet while the server runs (`factory serve --tailnet`).

It runs `tailscale serve <port>` in the foreground as a child of the server and stops it when the server
stops. A port that something already serves is left alone. Sharing counts as started only once
`tailscale serve status --json` lists the port (at the top level or under a `Foreground` session); what the child
prints is only shown to the operator, never parsed. Until then the share is pending, and a watcher thread reports
a later success, or the child exiting. Funnel is checked before the child starts, and again on the answer that
first lists the port: if it's on then, the child is stopped and the page isn't shared. Only `status --json`, `serve status --json`
and `serve <port>` are ever run: never `funnel`, never `--bg`. $FACTORY_TAILSCALE names the command.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

MAC_APP = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
TIMEOUT = 10  # seconds for each `tailscale` call
EARLY_EXIT = 1  # seconds a started `tailscale serve` must stay up before its port is looked for
SHARE_WAIT = 3  # seconds `start()` waits for the port to be served before returning a pending share
POLL = 0.5  # seconds between checks of the child and of `serve status --json`
STOP_WAIT = 5  # seconds to wait after SIGTERM before killing it
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
FUNNEL_ON = "this machine has Tailscale Funnel turned on (public internet); turn it off to share"


class Unavailable(Exception):
    """The tailnet can't be shared; the message is the one-line reason."""


class Funnel(Unavailable):
    """Funnel is on in the `serve status --json` answer that lists the port."""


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


def _ports_in(config: dict) -> set[int]:
    """The local ports one serve config (the top level, or a `Foreground` session) proxies to."""
    targets: list[object] = []
    web, tcp = config.get("Web"), config.get("TCP")
    for site in web.values() if isinstance(web, dict) else ():
        handlers = site.get("Handlers") if isinstance(site, dict) else None
        for handler in handlers.values() if isinstance(handlers, dict) else ():
            if isinstance(handler, dict):
                targets.append(handler.get("Proxy"))
    for forward in tcp.values() if isinstance(tcp, dict) else ():
        if isinstance(forward, dict):
            targets.append(forward.get("TCPForward"))
    return {port for port in map(_port, targets) if port is not None}


def _configs(status: dict) -> list[dict]:
    """The top-level serve config and every `Foreground.<session>` one (a foreground `tailscale serve`)."""
    sessions = status.get("Foreground")
    return [status, *(s for s in sessions.values() if isinstance(s, dict))] if isinstance(sessions, dict) else [status]


def served_ports(status: dict) -> set[int]:
    """The local ports that `tailscale serve status --json` says are served, in the foreground or not."""
    return set().union(*map(_ports_in, _configs(status)))


def funnel_on(status: dict) -> bool:
    """Whether `tailscale serve status --json` has Funnel (the public internet) turned on anywhere."""
    return any(isinstance(allow := config.get("AllowFunnel"), dict) and any(allow.values())
               for config in _configs(status))


def _serve_status(binary: str) -> dict | None:
    out = _run(binary, "serve", "status", "--json")
    try:
        status = json.loads(out) if out.strip() else None
    except ValueError:
        status = None
    return status if isinstance(status, dict) else None


def _serving(binary: str, port: int) -> bool:
    """Whether `serve status --json` lists `port` now; a failing or unreadable answer counts as not yet.
    Raises Funnel when the answer that lists it has Funnel turned on."""
    try:
        status = _serve_status(binary)
    except Unavailable:
        return False
    if status is None or port not in served_ports(status):
        return False
    if funnel_on(status):
        raise Funnel(FUNNEL_ON)
    return True


def is_served(binary: str, port: int) -> bool:
    """Whether something already serves `port` on the tailnet. Funnel turned on refuses sharing altogether:
    the page has no login, and the tailnet name is the one extra Host it would answer to."""
    status = _serve_status(binary)
    if status is None:
        return False
    if funnel_on(status):
        raise Unavailable(FUNNEL_ON)
    return port in served_ports(status)


@dataclass
class Share:
    """The tailnet name the page is shared on; `proc` is the `tailscale serve` this process started, if any.

    `shared` says whether Tailscale lists the port as served yet; a share without `proc` was served already.
    """
    name: str
    proc: subprocess.Popen | None = None
    output: Path | None = None
    binary: str = ""
    port: int = 0
    shared: bool = False
    _stopping: threading.Event = field(default_factory=threading.Event, repr=False)
    _watcher: threading.Thread | None = field(default=None, repr=False)

    @classmethod
    def start(cls, port: int) -> Share:
        binary = find()
        if not binary:
            raise Unavailable("tailscale not found (set FACTORY_TAILSCALE)")
        share = cls(name(binary), binary=binary, port=port)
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
        began = time.monotonic()
        while True:
            if (code := share.proc.poll()) is not None:
                reason = share._exit_reason(code)
                share.stop()
                raise Unavailable(f"tailscale serve stopped at once: {reason}")
            waited = time.monotonic() - began
            try:
                serving = waited >= EARLY_EXIT and _serving(binary, port)
            except Funnel:
                share.stop()
                raise Unavailable(FUNNEL_ON) from None
            if serving:
                share.shared = True
                return share
            if waited >= SHARE_WAIT:
                return share
            time.sleep(POLL)

    def output_lines(self) -> list[str]:
        """What the `tailscale serve` child has printed so far: its non-blank lines, stripped."""
        if not self.output:
            return []
        try:
            text = self.output.read_text(errors="replace")
        except OSError:
            return []
        return [line.strip() for line in text.splitlines() if line.strip()]

    def _exit_reason(self, code: int) -> str:
        lines = self.output_lines()
        return lines[-1] if lines else f"exit status {code}"

    def watch(self, on_shared: Callable[[], None], on_ended: Callable[[str], None],
              on_refused: Callable[[str], None]) -> None:
        """Report, from a daemon thread, when the port gets served and when the child exits on its own. If Funnel
        is on once the port is served, it stops the child and reports that instead."""
        if not self.proc:
            return

        def run() -> None:
            while not self._stopping.wait(POLL):
                if (code := self.proc.poll()) is not None:
                    reason = self._exit_reason(code)
                    if not self._stopping.is_set():
                        on_ended(reason)
                    return
                if self.shared:
                    continue
                try:
                    serving = _serving(self.binary, self.port)
                except Funnel as e:
                    if not self._stopping.is_set():
                        self.stop()
                        on_refused(str(e))
                    return
                if serving and not self._stopping.is_set():
                    self.shared = True
                    on_shared()

        self._watcher = threading.Thread(target=run, name="tailscale-serve-watch", daemon=True)
        self._watcher.start()

    def stop(self) -> None:
        """Stop the `tailscale serve` this process started; a serve that was already there is never touched."""
        self._stopping.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=STOP_WAIT)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self._watcher and self._watcher is not threading.current_thread():
            self._watcher.join(timeout=STOP_WAIT)
        if self.output:
            self.output.unlink(missing_ok=True)
            self.output = None


start = Share.start
