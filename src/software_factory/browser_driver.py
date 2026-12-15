"""`browser run`: drive the job's headless browser through a few steps in one session.

The sandbox copies this file next to the job's browser script (`<job folder>/sandbox/browser`) and runs it with
`python -I`, so it uses the standard library only and imports nothing from software_factory. It starts Chromium as
one process with `--remote-debugging-pipe` and speaks the DevTools protocol over that pipe: no port, no WebSocket.
A step never waits for a page to finish loading, so a page that keeps an event stream open still works.

    browser run [--wait=<seconds>] [--window-size=<W>,<H>] <step> [<step> ...]

Exit codes: 0 when every step passed, 1 when a step failed (or Chromium didn't start), 2 for a usage error.
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

# sandbox.py rewrites these two lines when it copies this file, so the flags have one source of truth.
FLAGS: tuple[str, ...] = ()
SECONDS = 60
MARGIN = 5  # the driver stops itself this long before the script's watchdog would
START_SECONDS = 15
POLL = 0.1
MIN_PYTHON = (3, 8)  # the oldest Python this driver runs on: it uses := (3.8); annotations are strings via __future__
USAGE_EXIT = 2

USAGE = ("usage: browser run [--wait=<seconds>] [--window-size=<W>,<H>] <step>... "
         "(steps: goto <url>, wait <selector>, click <selector>, type <selector> <text>, press <key>, "
         "screenshot <path>, dom, text <selector>, eval <expression>)")
ARITY = {"goto": 1, "wait": 1, "click": 1, "type": 2, "press": 1, "screenshot": 1, "dom": 0, "text": 1, "eval": 1}
# key: (code, windowsVirtualKeyCode, text)
KEYS: dict[str, tuple[str, int, str]] = {
    "Enter": ("Enter", 13, "\r"), "Tab": ("Tab", 9, ""), "Escape": ("Escape", 27, ""),
    "Backspace": ("Backspace", 8, ""), "Delete": ("Delete", 46, ""), "Space": ("Space", 32, " "),
    "ArrowUp": ("ArrowUp", 38, ""), "ArrowDown": ("ArrowDown", 40, ""), "ArrowLeft": ("ArrowLeft", 37, ""),
    "ArrowRight": ("ArrowRight", 39, ""), "Home": ("Home", 36, ""), "End": ("End", 35, ""),
}


class UsageError(Exception):
    pass


class Failure(Exception):
    """A step failed: the message is the reason."""


class ProtocolError(Failure):
    """The browser answered a command with an error (as opposed to the page's script throwing)."""


class Exited(Failure):
    """Chromium closed the pipe."""


@dataclass
class Options:
    wait: float = 10.0
    width: int = 1280
    height: int = 900


@dataclass
class Step:
    name: str
    args: list[str]

    @property
    def text(self) -> str:
        return " ".join([self.name, *self.args])


def key_event(key: str) -> dict[str, Any] | None:
    """The fields of Input.dispatchKeyEvent for a key name `press` accepts, or None."""
    if key in KEYS:
        code, vk, text = KEYS[key]
        return {"key": " " if key == "Space" else key, "code": code, "windowsVirtualKeyCode": vk,
                **({"text": text} if text else {})}
    if len(key) == 1 and key.isprintable() and not key.isspace():
        code = f"Key{key.upper()}" if key.isascii() and key.isalpha() else f"Digit{key}" if key.isdigit() else ""
        vk = ord(key.upper()) if key.isascii() and key.isalnum() else 0
        return {"key": key, "code": code, "windowsVirtualKeyCode": vk, "text": key}
    return None


def parse(argv: list[str]) -> tuple[Options, list[Step]]:
    options, i = Options(), 0
    while i < len(argv) and argv[i].startswith("--"):
        name, eq, value = argv[i].partition("=")
        if name == "--wait" and eq:
            try:
                wait = float(value)
            except ValueError:
                wait = 0
            if not 0 < wait <= 60:
                raise UsageError(f"--wait must be a number of seconds above 0 and at most 60, got {value!r}")
            options.wait = wait
        elif name == "--window-size" and eq:
            w, _, h = value.partition(",")
            if not (w.isdigit() and h.isdigit() and int(w) > 0 and int(h) > 0):
                raise UsageError(f"--window-size must be <width>,<height> in pixels, got {value!r}")
            options.width, options.height = int(w), int(h)
        else:
            raise UsageError(f"unknown option {argv[i]!r}")
        i += 1
    steps = []
    while i < len(argv):
        name = argv[i]
        if name not in ARITY:
            raise UsageError(f"unknown step {name!r}")
        args = argv[i + 1:i + 1 + ARITY[name]]
        if len(args) < ARITY[name]:
            raise UsageError(f"{name} needs {ARITY[name]} argument{'s' if ARITY[name] > 1 else ''}")
        if name == "press" and key_event(args[0]) is None:
            raise UsageError(f"press doesn't know the key {args[0]!r}")
        steps.append(Step(name, args))
        i += 1 + ARITY[name]
    if not steps:
        raise UsageError("no steps")
    return options, steps


# ---- the pipe's framing: JSON messages, each ended by a NUL byte ------------------------------------------------


def encode(msg: dict) -> bytes:
    return json.dumps(msg).encode() + b"\0"


class Decoder:
    """Turns chunks read from the pipe into complete messages."""

    def __init__(self) -> None:
        self.buffer = b""

    def feed(self, chunk: bytes) -> Iterator[dict]:
        self.buffer += chunk
        *messages, self.buffer = self.buffer.split(b"\0")
        for message in messages:
            yield json.loads(message)


class Pipe:
    """Chromium's end of `--remote-debugging-pipe`: it reads commands on fd 3 and writes replies on fd 4."""

    def __init__(self, binary: str, options: Options, profile: Path):
        commands_r, self.commands = os.pipe()
        self.replies, replies_w = os.pipe()
        self.log = tempfile.TemporaryFile()
        argv = [binary, *FLAGS, f"--user-data-dir={profile}", "--remote-debugging-pipe",
                f"--window-size={options.width},{options.height}"]

        def onto_3_and_4() -> None:
            # Lift both ends above 4 first so one dup2 can't overwrite the other. Not a
            # `sh -c 'exec "$@" 3<&N'` redirect: dash (Ubuntu's sh) rejects fd numbers above 9.
            high_r = fcntl.fcntl(commands_r, fcntl.F_DUPFD, 10)
            high_w = fcntl.fcntl(replies_w, fcntl.F_DUPFD, 10)
            os.dup2(high_r, 3)
            os.dup2(high_w, 4)

        try:
            self.process = subprocess.Popen(
                argv, pass_fds=(3, 4), preexec_fn=onto_3_and_4, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=self.log, start_new_session=True)
        finally:
            os.close(commands_r)
            os.close(replies_w)

    def write(self, data: bytes) -> None:
        try:
            while data:
                data = data[os.write(self.commands, data):]
        except OSError:
            raise Exited("Chromium exited") from None

    def read(self, timeout: float) -> bytes | None:
        """Some bytes, or None when nothing came within `timeout` seconds."""
        ready, _, _ = select.select([self.replies], [], [], max(timeout, 0))
        if not ready:
            return None
        chunk = os.read(self.replies, 1 << 16)
        if not chunk:
            raise Exited("Chromium exited")
        return chunk

    def stderr_tail(self, lines: int = 5) -> str:
        self.log.seek(0)
        text = self.log.read().decode(errors="replace").strip().splitlines()
        return " / ".join(text[-lines:]) or f"exit {self.process.poll()}"

    def close(self) -> None:
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except OSError:
                    pass
                self.process.wait()
        for fd in (self.commands, self.replies):
            try:
                os.close(fd)
            except OSError:
                pass
        self.log.close()


class Session:
    """One tab of the browser: sends commands and matches replies by id, ignoring events."""

    def __init__(self, pipe: Pipe, deadline: float):
        self.pipe, self.deadline = pipe, deadline
        self.decoder, self.next_id, self.session_id = Decoder(), 0, None

    def call(self, method: str, params: dict | None = None, *, until: float | None = None) -> dict:
        self.next_id += 1
        msg: dict[str, Any] = {"id": self.next_id, "method": method, "params": params or {}}
        if self.session_id:
            msg["sessionId"] = self.session_id
        self.pipe.write(encode(msg))
        until = min(until or self.deadline, self.deadline)
        while True:
            left = until - time.monotonic()
            if left <= 0:
                raise TimeoutError(method)
            chunk = self.pipe.read(left)
            for reply in self.decoder.feed(chunk or b""):
                if reply.get("id") == self.next_id:
                    if "error" in reply:
                        raise ProtocolError(reply["error"].get("message", "the browser refused " + method))
                    return reply.get("result", {})

    def start(self, options: Options) -> None:
        until = time.monotonic() + START_SECONDS
        target = self.call("Target.createTarget", {"url": "about:blank"}, until=until)["targetId"]
        self.session_id = self.call("Target.attachToTarget", {"targetId": target, "flatten": True},
                                    until=until)["sessionId"]
        self.call("Emulation.setDeviceMetricsOverride", {"width": options.width, "height": options.height,
                                                         "deviceScaleFactor": 1, "mobile": False}, until=until)
        self.call("Page.enable", until=until)
        self.call("Runtime.enable", until=until)


# ---- the steps ------------------------------------------------------------------------------------------------------


def query(selector: str) -> str:
    """JavaScript for the first element matching `selector`, which goes in only as a JSON string."""
    return f"document.querySelector({json.dumps(selector)})"


def evaluate(session, expression: str) -> Any:
    result = session.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
    if details := result.get("exceptionDetails"):
        text = details.get("exception", {}).get("description") or details.get("text") or "the script threw"
        raise Failure(text.splitlines()[0])
    return result.get("result", {}).get("value")


class Runner:
    def __init__(self, session, wait: float, deadline: float, out: TextIO):
        self.session, self.wait_seconds, self.deadline, self.out = session, wait, deadline, out

    def check_deadline(self) -> None:
        if time.monotonic() >= self.deadline:
            raise Failure(f"out of time: the whole run is limited to {SECONDS} seconds")

    def wait(self, selector: str) -> None:
        until = time.monotonic() + self.wait_seconds
        while True:
            self.check_deadline()
            try:
                if evaluate(self.session, f"{query(selector)} !== null"):
                    return
            except ProtocolError:  # the page is between documents: its old context is gone
                pass
            if time.monotonic() >= until:
                raise Failure(f"no element matches {selector!r} after {self.wait_seconds:g}s")
            time.sleep(POLL)

    def goto(self, url: str) -> None:
        result = self.session.call("Page.navigate", {"url": url})
        if error := result.get("errorText"):
            raise Failure(f"can't load {url}: {error}")

    def click(self, selector: str) -> None:
        self.wait(selector)
        evaluate(self.session, f"{query(selector)}.scrollIntoView({{block: 'center', inline: 'center'}})")
        x, y, width, height = evaluate(self.session, f"(() => {{ const r = {query(selector)}"
                                                     ".getBoundingClientRect(); return [r.x, r.y, r.width, r.height] })()")
        if not width or not height:
            raise Failure(f"the element matching {selector!r} has no size, so there is nothing to click")
        point = {"x": x + width / 2, "y": y + height / 2}
        self.session.call("Input.dispatchMouseEvent", {"type": "mouseMoved", **point})
        for kind in ("mousePressed", "mouseReleased"):
            self.session.call("Input.dispatchMouseEvent", {"type": kind, **point, "button": "left", "clickCount": 1})

    def type(self, selector: str, text: str) -> None:
        self.wait(selector)
        evaluate(self.session, f"{query(selector)}.focus()")
        self.session.call("Input.insertText", {"text": text})

    def press(self, key: str) -> None:
        event = key_event(key)
        self.session.call("Input.dispatchKeyEvent", {"type": "keyDown", **event})
        self.session.call("Input.dispatchKeyEvent", {"type": "keyUp", **{k: v for k, v in event.items() if k != "text"}})

    def screenshot(self, path: str) -> None:
        data = base64.b64decode(self.session.call("Page.captureScreenshot", {"format": "png"})["data"])
        try:
            Path(path).write_bytes(data)
        except OSError as e:
            raise Failure(f"can't write {path}: {e.strerror or e}") from None

    def dom(self) -> None:
        self.print(evaluate(self.session, "document.documentElement.outerHTML"))

    def text(self, selector: str) -> None:
        self.wait(selector)
        self.print(evaluate(self.session, f"{query(selector)}.innerText"))

    def eval(self, expression: str) -> None:
        """Run the expression once, without waiting: strings print as-is, other values as JSON."""
        value = evaluate(self.session, expression)
        self.print(value if value is None or isinstance(value, str) else json.dumps(value))

    def print(self, value: Any) -> None:
        self.out.write(f"{'' if value is None else value}\n")
        self.out.flush()


def run_steps(session, steps: list[Step], wait: float, deadline: float, out: TextIO) -> None:
    """Run the steps in order; the first that fails raises a Failure naming it."""
    runner = Runner(session, wait, deadline, out)
    for n, step in enumerate(steps, 1):
        try:
            runner.check_deadline()
            getattr(runner, step.name)(*step.args)
        except TimeoutError:
            reason = f"out of time: the whole run is limited to {SECONDS} seconds"
        except Failure as e:
            reason = str(e)
        else:
            continue
        raise Failure(f"step {n} ({step.text}) failed: {reason}")


def main(argv: list[str]) -> int:
    """`argv` is the browser binary, then the arguments after `run`."""
    try:
        if not argv:
            raise UsageError("no browser binary")
        options, steps = parse(argv[1:])
    except UsageError as e:
        print(f"browser run: {e}\n{USAGE}", file=sys.stderr)
        return USAGE_EXIT
    deadline = time.monotonic() + SECONDS - MARGIN
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # the script's watchdog: still close Chromium
    profile = Path(os.environ.get("TMPDIR") or tempfile.gettempdir()) / "browser-profile"
    pipe = None
    try:
        pipe = Pipe(argv[0], options, profile)
        session = Session(pipe, deadline)
        try:
            session.start(options)
        except (TimeoutError, Exited):
            print(f"browser run: Chromium didn't start: {pipe.stderr_tail()}", file=sys.stderr)
            return 1
        run_steps(session, steps, options.wait, deadline, sys.stdout)
        return 0
    except Failure as e:
        print(f"browser run: {e}", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"browser run: Chromium didn't start: {e}", file=sys.stderr)
        return 1
    finally:
        if pipe:
            pipe.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
