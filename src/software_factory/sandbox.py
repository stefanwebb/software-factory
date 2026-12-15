"""Run agents inside Anthropic's sandbox runtime (`srt`).

`srt` wraps a whole process tree in an OS sandbox (Seatbelt on macOS,
bubblewrap on Linux) and routes its network through a proxy with a domain
allowlist. Each agent run gets its own generated settings file, so each gets
only what its role needs:

| Who             | Reads (in your home folder)          | Writes                                   | Network                    |
|-----------------|--------------------------------------|------------------------------------------|----------------------------|
| builder, merger | the repo, toolchains, its own config | the job's worktree, the git objects and refs it commits to, caches | Anthropic + allowed_domains |
| other roles     | the same                             | only its own Claude config and temp dir  | Anthropic + allowed_domains |

A role listed in `[sandbox] loopback` may also bind local ports and connect to
anything listening on this machine's loopback (a dev server, an editor's local
bridge); see docs/security/sandbox.mdx for what that opens. Such a role also
gets a headless browser when one is installed (`[sandbox] browser`): Chromium
as a single process, so it starts inside the sandbox and reaches only what the
agent does. `browser run` also needs a Python the sandbox may read
(`[sandbox] python`, else the factory's own); without one those roles keep the
plain commands only. When those roles get no browser, or one without `run`,
`Sandbox.browser_status()` says why, and `factory serve`, `factory doctor`, the
page and the agents' prompts report it.
`[sandbox] unix_sockets` lists socket paths every role may use.

Everything outside your home folder (system files, Homebrew, /usr) stays
readable; that is how the sandbox runtime works. The orchestrator itself, which
pushes and calls GitHub, is not sandboxed. Agents get a clean environment: no
tokens but their own Claude login, and their Claude config lives in the job
folder, never in your ~/.claude.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .browser_driver import MIN_PYTHON, USAGE_EXIT
from .config import Config, ConfigError

ANTHROPIC = ["api.anthropic.com"]
TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
REDACTED = "[redacted]"
WRITERS = ("builder", "merger")  # the roles that edit and commit in the job's worktree
# Chromium normally starts helper processes that find each other through a Mach service (macOS) or a user
# namespace (Linux), both of which the sandbox refuses. As one process it needs neither.
BROWSER_FLAGS = ("--headless", "--no-sandbox", "--single-process", "--no-zygote", "--in-process-gpu", "--disable-gpu",
                 "--hide-scrollbars")
BROWSER_SECONDS = 60  # a page that never finishes loading mustn't hold an agent up for longer
BROWSER_SCRIPT = """#!/bin/sh
# The headless browser for this job's agents: Chromium as one process, so it starts inside the sandbox.
# Each call is stopped after {seconds} seconds. `browser run <step>...` drives one session through a few steps
# (browser_driver.py, next to this script); any other call goes straight to Chromium.
if [ "$1" = run ]; then
shift
{run}
else
{browser} {flags} --user-data-dir="$TMPDIR/browser-profile" "$@" &
fi
pid=$!
( sleep {seconds}; kill "$pid" 2>/dev/null ) >/dev/null 2>&1 &
watchdog=$!
wait "$pid"
code=$?
kill "$watchdog" 2>/dev/null
exit $code
"""
RUN_WITH_PYTHON = '{python} -I {driver} {browser} "$@" &'
RUN_UNAVAILABLE = "printf '%s\\n' {line} >&2\nexit {code}"  # the browser without `browser run`: say why
PLAYWRIGHT_CACHES = ("~/Library/Caches/ms-playwright", "~/.cache/ms-playwright")
MISSING_REASON = "none was found on this machine"
MISSING_REMEDY = "Set [sandbox] browser to a Chromium-family binary, or run `npx playwright install chromium`."
LIMITED_REMEDY = ("Set [sandbox] python to a Python that isn't in your home folder, a folder above it or a folder "
                  "directly in it (Homebrew's, say), or run the factory from such a Python.")
PYTHON_QUERY_SECONDS = 5
# Runs under Python 2 as well, so that an old Python is reported as too old rather than as a failed query.
PYTHON_QUERY = "import sys; print(getattr(sys, 'base_prefix', sys.prefix)); print('%d.%d' % sys.version_info[:2])"
KEEP_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ")


class SandboxError(Exception):
    pass


def redact(text: str, secrets: Iterable[str]) -> str:
    """`text` with every exact occurrence of each secret replaced by [redacted]."""
    for secret in secrets:
        if secret and secret in text:
            text = text.replace(secret, REDACTED)
    return text


def redact_data(value: Any, secrets: Iterable[str]) -> tuple[Any, bool]:
    """Redact every string in nested dicts and lists (not dict keys) and say whether anything changed.

    When nothing matched, the input itself comes back."""
    secrets = [s for s in secrets if s]
    if not secrets:
        return value, False
    if isinstance(value, str):
        out = redact(value, secrets)
        return (out, True) if out != value else (value, False)
    if isinstance(value, dict):
        items = {k: redact_data(v, secrets) for k, v in value.items()}
        if any(changed for _, changed in items.values()):
            return {k: v for k, (v, _) in items.items()}, True
        return value, False
    if isinstance(value, list):
        items = [redact_data(v, secrets) for v in value]
        if any(changed for _, changed in items):
            return [v for v, _ in items], True
        return value, False
    return value, False


@dataclass
class Launch:
    """How to start one sandboxed process: wrap its argv and give it this environment."""
    binary: str
    settings: Path
    tmp: Path
    env: dict[str, str]
    profile: dict = field(default_factory=dict)

    def wrap(self, cmd: list[str]) -> list[str]:
        # srt runs its command through `bash -c` without escaping, so pass one
        # quoted string. It also forces TMPDIR=/tmp/claude, so set ours inside.
        script = f"export TMPDIR={shlex.quote(str(self.tmp))}; exec {shlex.join(cmd)}"
        return [self.binary, "--settings", str(self.settings), "-c", script]


@dataclass
class BrowserStatus:
    """Whether the roles in `[sandbox] loopback` get a headless browser: "available" (with `browser run`, which
    `python` runs), "limited" (the plain commands, but no Python for `browser run`) or "missing"."""
    state: str
    roles: list[str]
    binary: Path | None = None
    reason: str = ""
    remedy: str = ""
    python: Path | None = None

    @property
    def warning(self) -> bool:
        return self.state != "available"

    @property
    def message(self) -> str:
        if not self.warning:
            return f"headless browser for those roles: {self.binary}"
        if self.state == "limited":
            return (f"The [sandbox] loopback roles ({', '.join(self.roles)}) have a headless browser for screenshots "
                    f"and DOM dumps, but no `browser run` to interact with pages: {self.reason}. {self.remedy}")
        return (f"The [sandbox] loopback roles ({', '.join(self.roles)}) have no headless browser: {self.reason}. "
                f"{self.remedy}")

    @property
    def prompt_line(self) -> str:
        """The line a loopback role's prompt gets in place of the browser commands; "" when there is a browser, even
        one without `browser run` (the prompt says that itself)."""
        if self.state != "missing":
            return ""
        return (f"Headless browser: none, because {self.reason}. The operator has been told. Say in your report that "
                "the page wasn't loaded and why, and don't look for, install or start another browser.")

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "roles": list(self.roles), "binary": str(self.binary) if self.binary else None,
                "reason": self.reason, "remedy": self.remedy, "message": self.message,
                "python": str(self.python) if self.python else None}


def find_browser(configured: str = "") -> Path | None:
    """The headless browser binary: `configured` (a path, or a name on PATH), else the newest
    chrome-headless-shell that Playwright installed, else None."""
    if configured:
        path = Path(configured).expanduser()
        found = path if path.is_file() else Path(which) if (which := shutil.which(configured)) else None
        return found.resolve() if found else None
    found = []
    for cache in PLAYWRIGHT_CACHES:
        for folder in Path(cache).expanduser().glob("chromium_headless_shell-*"):
            revision = folder.name.rsplit("-", 1)[1]
            for binary in (*folder.glob("*/chrome-headless-shell"), *folder.glob("*/headless_shell")):
                if revision.isdigit() and binary.is_file() and os.access(binary, os.X_OK):
                    found.append((int(revision), binary.resolve()))
    return max(found)[1] if found else None


def browser_driver() -> str:
    """The source of `browser run`'s driver as it is copied into a job, with the flags and time limit filled in."""
    text = (Path(__file__).parent / "browser_driver.py").read_text()
    for line, value in (("FLAGS: tuple[str, ...] = ()", f"FLAGS: tuple[str, ...] = {BROWSER_FLAGS!r}"),
                        ("SECONDS = 60", f"SECONDS = {BROWSER_SECONDS}")):
        if f"\n{line}\n" not in text:
            raise SandboxError(f"browser_driver.py has no line {line!r} to fill in")
        text = text.replace(f"\n{line}\n", f"\n{value}\n", 1)
    return text


def folder_problem(executable: Path, prefix: Path) -> tuple[list[Path], Path | None]:
    """The folders of a Python (its executable's and its base prefix) that `browser run`'s driver needs to read inside
    the sandbox, or no folders and the first one that can't be opened. A Python installed straight into the home
    folder, or into a folder directly in it such as ~/.local, would open far more than Python."""
    home = Path.home().resolve()
    folders = [executable.resolve().parent, prefix.resolve()]
    for folder in folders:
        if folder == home or folder in home.parents or folder.parent == home:
            return [], folder
    return folders, None


def python_reads() -> tuple[list[Path], str]:
    """The folders of the factory's own Python that `browser run`'s driver needs to read inside the sandbox, or no
    folders and the reason (see `folder_problem`)."""
    folders, bad = folder_problem(Path(sys.executable), Path(sys.base_prefix))
    if bad:
        return [], (f"the factory's Python is in {bad}, and letting the sandbox read that folder would open "
                    "too much of your home folder")
    return folders, ""


@dataclass
class RunPython:
    """The Python `browser run` uses and the folders it needs to read, or no executable and why not."""
    executable: Path | None
    folders: list[Path]
    problem: str = ""


def query_python(value: str) -> RunPython:
    """The Python `[sandbox] python` names (a path, or a name on PATH), if it is new enough for the driver and the
    sandbox can read its folders without opening the home folder; else the reason it can't be used."""
    path = Path(value).expanduser()
    found = path if path.is_file() else Path(which) if (which := shutil.which(value)) else None
    if not found:
        return RunPython(None, [], "it wasn't found (not a file, and not a name on PATH)")
    exe = found.resolve()
    try:
        res = subprocess.run([str(exe), "-I", "-c", PYTHON_QUERY], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=PYTHON_QUERY_SECONDS)
    except subprocess.TimeoutExpired:
        return RunPython(None, [], f"asking it for its version didn't answer within {PYTHON_QUERY_SECONDS} seconds")
    except OSError as e:
        return RunPython(None, [], f"asking it for its version failed: {e}")
    if res.returncode != 0:
        detail = (res.stderr.strip().splitlines() or [f"exit {res.returncode}"])[-1]
        return RunPython(None, [], f"asking it for its version failed: {detail}")
    lines = res.stdout.splitlines()
    major, _, minor = lines[1].strip().partition(".") if len(lines) == 2 else ("", "", "")
    if not (major.isdigit() and minor.isdigit()):
        return RunPython(None, [], f"asking it for its version failed: it printed {res.stdout.strip()!r}")
    version = (int(major), int(minor))
    if version < MIN_PYTHON:
        return RunPython(None, [], f"it is Python {major}.{minor}, and browser run needs "
                                   f"{'.'.join(map(str, MIN_PYTHON))} or later")
    prefix = Path(lines[0])
    if not lines[0] or not prefix.is_absolute():
        return RunPython(None, [], "asking it for its version failed: it reported a base prefix that isn't an "
                                   f"absolute path: {lines[0]!r}")
    folders, bad = folder_problem(exe, prefix)
    if bad:
        return RunPython(None, [], f"it is in {bad}, and letting the sandbox read that folder would open too much "
                                   "of your home folder")
    return RunPython(exe, folders)


def _paths(items: list[str]) -> list[Path]:
    return [Path(p).expanduser().resolve() for p in items]


def _unique(paths: list[Path]) -> list[str]:
    out: list[str] = []
    for p in paths:
        if str(p) not in out:
            out.append(str(p))
    return out


class Sandbox:
    def __init__(self, config: Config):
        self.config = config
        s = config.data.get("sandbox", {})
        self.enabled = bool(s.get("enabled", False))
        # Linux's srt runs bwrap with --unshare-pid --die-with-parent: what a sandboxed run leaves is killed with it.
        self.pid_namespace = sys.platform.startswith("linux")
        self.binary = os.environ.get("FACTORY_SRT") or s.get("binary", "srt")
        self.token_file = Path(s.get("token_file", "~/.software-factory/oauth-token")).expanduser()
        self.domains = list(s.get("allowed_domains", []))
        self.read = list(s.get("read", []))
        self.write = list(s.get("write", []))
        self.passthrough = list(s.get("env", []))
        self.loopback = self._strings(s, "loopback")
        self.unix_sockets = self._strings(s, "unix_sockets")
        self.browser_setting = s.get("browser", "")
        if not isinstance(self.browser_setting, str):
            raise ConfigError(f"[sandbox] browser must be a string, got {self.browser_setting!r}")
        self.python_setting = s.get("python", "")
        if not isinstance(self.python_setting, str):
            raise ConfigError(f"[sandbox] python must be a string, got {self.python_setting!r}")
        self._queried: dict[str, RunPython] = {}

    @staticmethod
    def _strings(table: dict, key: str) -> list[str]:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"[sandbox] {key} must be a list of strings, got {value!r}")
        return value

    def local_ports(self, role: str) -> bool:
        """Whether this role's sandbox may bind local ports and connect to the machine's loopback."""
        return role in self.loopback

    def browser(self, role: str) -> Path | None:
        """The headless browser binary this role's sandbox gets: only a role that may use local ports has one, with
        or without a Python for `browser run`."""
        if not (self.enabled and self.local_ports(role)):
            return None
        status = self.browser_status()
        return status.binary if status and status.state != "missing" else None

    def run_python(self) -> RunPython:
        """The Python `browser run` uses: `[sandbox] python` when it is set (asked once), else the factory's own."""
        if setting := self.python_setting:
            if setting not in self._queried:
                self._queried[setting] = query_python(setting)
            return self._queried[setting]
        folders, unsafe = python_reads()
        return RunPython(Path(sys.executable).resolve() if folders else None, folders, unsafe)

    def browser_status(self) -> BrowserStatus | None:
        """Whether the roles in `[sandbox] loopback` get a headless browser, and why not; None when the sandbox is off
        or no role is in `loopback`. No browser at all is "missing"; one without a Python for `browser run` is
        "limited"."""
        if not (self.enabled and self.loopback):
            return None
        browser = find_browser(self.browser_setting)
        if not browser:
            return BrowserStatus("missing", self.loopback, reason=MISSING_REASON, remedy=MISSING_REMEDY)
        python = self.run_python()
        if not python.executable:
            return BrowserStatus("limited", self.loopback, binary=browser, reason=python.problem,
                                 remedy=LIMITED_REMEDY)
        return BrowserStatus("available", self.loopback, binary=browser, python=python.executable)

    @staticmethod
    def browser_command(job_dir: Path) -> Path:
        """Where a job's agents find the script that starts the headless browser."""
        return job_dir.resolve() / "sandbox" / "browser"

    # ---- prerequisites ------------------------------------------------------

    def credentials(self) -> dict[str, str]:
        """The agents' Claude login: CLAUDE_CODE_OAUTH_TOKEN (env or token file), else ANTHROPIC_API_KEY."""
        token = os.environ.get(TOKEN_VAR, "").strip()
        if not token and self.token_file.is_file():
            token = self.token_file.read_text().strip()
        if token:
            return {TOKEN_VAR: token}
        if key := os.environ.get("ANTHROPIC_API_KEY", "").strip():
            return {"ANTHROPIC_API_KEY": key}
        return {}

    def secrets(self) -> list[str]:
        """Values that must never leave in a commit."""
        return [v for v in self.credentials().values() if len(v) >= 8]

    def problems(self) -> list[str]:
        if not self.enabled:
            return []
        out = []
        if shutil.which(self.binary) is None:
            out.append(f"the sandbox runtime `{self.binary}` isn't installed: "
                       "npm install -g @anthropic-ai/sandbox-runtime (or set [sandbox] enabled = false)")
        if not self.credentials():
            out.append(f"sandboxed agents have no Claude login: run `claude setup-token` in a terminal, then "
                       f"`factory token` to save it to {self.token_file} (or set {TOKEN_VAR})")
        if self.python_setting and (problem := self.run_python().problem):
            out.append(f"[sandbox] python = {self.python_setting!r} can't be used for `browser run`: {problem}")
        return out

    def check(self) -> None:
        if problems := self.problems():
            raise SandboxError("sandbox: " + "; ".join(problems))

    # ---- profiles -----------------------------------------------------------

    def _binary_dirs(self, binary: str) -> list[Path]:
        """The directory of a binary and of whatever its symlink resolves to."""
        found = shutil.which(binary)
        if not found:
            return []
        return [Path(found).parent.resolve(), Path(found).resolve().parent]

    def _env(self, tmp: Path, gitconfig: Path, extra: dict[str, str]) -> dict[str, str]:
        env = {k: os.environ[k] for k in (*KEEP_ENV, *self.passthrough) if k in os.environ}
        venv = os.environ.get("VIRTUAL_ENV")
        if venv and "PATH" in env:  # the factory's own venv stays out
            env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep)
                                          if Path(p).resolve() != (Path(venv) / "bin").resolve())
        return env | {"TMPDIR": str(tmp), "GIT_CONFIG_GLOBAL": str(gitconfig), "GIT_TERMINAL_PROMPT": "0"} | extra

    def _gitconfig(self, folder: Path) -> Path:
        """Git can't read ~/.gitconfig in the sandbox; give it the repo user's identity and nothing else."""
        def get(key: str) -> str:
            res = subprocess.run(["git", "config", "--get", key], cwd=self.config.paths.repo,
                                 capture_output=True, text=True)
            return res.stdout.strip()
        lines = ["[commit]", "\tgpgsign = false"]
        name, email = get("user.name"), get("user.email")
        if name or email:
            lines[:0] = ["[user]", *([f"\tname = {name}"] if name else []), *([f"\temail = {email}"] if email else [])]
        path = folder / "gitconfig"
        path.write_text("\n".join(lines) + "\n")
        return path

    def _launch(self, folder: Path, name: str, *, cwd: Path, writes: list[Path], reads: list[Path],
                domains: list[str], env: dict[str, str], local_ports: bool = False) -> Launch:
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder.parent / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        repo = self.config.paths.repo.resolve()
        write = [*writes, tmp, *(p for p in _paths(self.write) if p.exists())]
        read = [repo, cwd.resolve(), folder.resolve(), *reads, *write, *_paths(self.read)]
        profile = {
            "network": {"allowedDomains": list(dict.fromkeys(domains)), "deniedDomains": [],
                        "allowLocalBinding": local_ports,
                        "allowUnixSockets": _unique(_paths(self.unix_sockets))},
            "filesystem": {
                "denyRead": _unique([Path.home().resolve(), self.token_file.resolve()]),
                "allowRead": _unique([p for p in read if p.exists()]),
                "allowWrite": _unique(write),
                "denyWrite": [],
            },
        }
        settings = folder / f"{name}.json"
        settings.write_text(json.dumps(profile, indent=2) + "\n")
        return Launch(self.binary, settings, tmp.resolve(), self._env(tmp.resolve(), self._gitconfig(folder), env),
                      profile)

    def agent(self, job_dir: Path, run_id: str, *, role: str, cwd: Path, claude: str,
              git_dirs: tuple[Path, Path] | None = None, mcp_config: Path | None = None,
              mcp_hosts: list[str] | None = None) -> Launch:
        """The launch for one agent run. The builder and the merger also get the job's worktree and git dirs
        (worktree gitdir, common dir); a role with MCP tools gets the servers file and its remote servers' hosts."""
        job_dir = job_dir.resolve()
        config_dir = job_dir / "claude"
        config_dir.mkdir(parents=True, exist_ok=True)
        writes = [config_dir]
        if role in WRITERS:
            if git_dirs is None:
                raise SandboxError(f"the {role} needs its worktree's git directories")
            git_dir, common = git_dirs
            writes += [cwd.resolve(), git_dir, common / "objects", common / "refs", common / "logs",
                       common / "packed-refs", common / "packed-refs.lock"]
        # Claude Code's Bash tool keeps its files under /tmp/claude-<uid>/ unless told otherwise.
        tmp = (job_dir / "tmp").resolve()
        env = {"CLAUDE_CONFIG_DIR": str(config_dir), "CLAUDE_CODE_TMPDIR": str(tmp),
               "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
               "DISABLE_AUTOUPDATER": "1", **self.credentials()}
        reads = [*self._binary_dirs(claude), *([mcp_config] if mcp_config else [])]
        if browser := self.browser(role):
            # `browser run` needs a Python inside the sandbox: [sandbox] python, or the factory's own.
            python = self.run_python()
            reads += [browser.parent, *(python.folders if python.executable else [])]
            script = self.browser_command(job_dir)
            script.parent.mkdir(parents=True, exist_ok=True)
            if python.executable:
                driver = script.parent / "browser_driver.py"
                driver.write_text(browser_driver())
                run = RUN_WITH_PYTHON.format(python=shlex.quote(str(python.executable)),
                                             driver=shlex.quote(str(driver)), browser=shlex.quote(str(browser)))
            else:
                run = RUN_UNAVAILABLE.format(line=shlex.quote(f"browser run: not available: {python.problem}"),
                                             code=USAGE_EXIT)
            script.write_text(BROWSER_SCRIPT.format(browser=shlex.quote(str(browser)), flags=" ".join(BROWSER_FLAGS),
                                                    seconds=BROWSER_SECONDS, run=run))
            script.chmod(0o755)
        return self._launch(job_dir / "sandbox", run_id, cwd=cwd, writes=writes, reads=reads,
                            domains=[*ANTHROPIC, *self.domains, *(mcp_hosts or [])], env=env,
                            local_ports=self.local_ports(role))

    # ---- self-test ----------------------------------------------------------

    def self_test(self, folder: Path, emit: Callable[[str, bool, str], None]) -> None:
        """Check, without spending tokens, that a reader agent's profile really holds."""
        folder.mkdir(parents=True, exist_ok=True)
        launch = self.agent(folder, "doctor", role="reviewer-code", cwd=self.config.paths.repo,
                            claude=self.config["claude"]["binary"])
        probes = {
            "runs a command": ("true", True),
            "reads the repo": (f"test -r {shlex.quote(str(self.config.paths.config))}", True),
            "can't list your home folder": ("ls ~ >/dev/null 2>&1", False),
            "can't write the main checkout": (f"touch {shlex.quote(str(self.config.paths.repo / '.srt-probe'))}", False),
            # A refusal by the sandbox's proxy, not just any failure.
            "refuses github.com": ("curl -sS -o /dev/null --max-time 20 https://github.com 2>&1 | grep -q 403", True),
        }
        for label, (script, should_pass) in probes.items():
            cmd = launch.wrap(["bash", "-c", script])
            try:
                res = subprocess.run(cmd, cwd=self.config.paths.repo, env=launch.env, capture_output=True,
                                     text=True, timeout=60)
                passed = (res.returncode == 0) == should_pass
                detail = "" if passed else (res.stderr.strip().splitlines() or [f"exit {res.returncode}"])[-1]
            except (OSError, subprocess.TimeoutExpired) as e:
                passed, detail = False, str(e)
            emit(f"sandbox {label}", passed, detail)
        (self.config.paths.repo / ".srt-probe").unlink(missing_ok=True)
