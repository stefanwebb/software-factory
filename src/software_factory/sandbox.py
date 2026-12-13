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
agent does. When those roles get none, `Sandbox.browser_status()` says why, and
`factory serve`, `factory doctor`, the page and the agents' prompts report it.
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
{python} -I {driver} {browser} "$@" &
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
PLAYWRIGHT_CACHES = ("~/Library/Caches/ms-playwright", "~/.cache/ms-playwright")
MISSING_REASON = "none was found on this machine"
MISSING_REMEDY = "Set [sandbox] browser to a Chromium-family binary, or run `npx playwright install chromium`."
WITHHELD_REMEDY = ("Run the factory from a Python that isn't your home folder, a folder above it or a folder directly in "
                   "it (such as ~/.local).")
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
    """Whether the roles in `[sandbox] loopback` get a headless browser: "available", "missing" or "withheld"."""
    state: str
    roles: list[str]
    binary: Path | None = None
    reason: str = ""
    remedy: str = ""

    @property
    def warning(self) -> bool:
        return self.state != "available"

    @property
    def message(self) -> str:
        if not self.warning:
            return f"headless browser for those roles: {self.binary}"
        return (f"The [sandbox] loopback roles ({', '.join(self.roles)}) have no headless browser: {self.reason}. "
                f"{self.remedy}")

    @property
    def prompt_line(self) -> str:
        """The line a loopback role's prompt gets in place of the browser commands; "" when there is a browser."""
        if not self.warning:
            return ""
        return (f"Headless browser: none, because {self.reason}. The operator has been told. Say in your report that "
                "the page wasn't loaded and why, and don't look for, install or start another browser.")

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "roles": list(self.roles), "binary": str(self.binary) if self.binary else None,
                "reason": self.reason, "remedy": self.remedy, "message": self.message}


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


def python_reads() -> tuple[list[Path], str]:
    """The folders of the factory's own Python that `browser run`'s driver needs to read inside the sandbox, or no
    folders and the reason. A Python installed straight into the home folder, or into a folder directly in it such as
    ~/.local, would open far more than Python, so then the roles get no browser."""
    home = Path.home().resolve()
    folders = [Path(sys.executable).resolve().parent, Path(sys.base_prefix).resolve()]
    for folder in folders:
        if folder == home or folder in home.parents or folder.parent == home:
            return [], (f"the factory's Python is in {folder}, and letting the sandbox read that folder would open "
                        "too much of your home folder")
    return folders, ""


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
        """The headless browser binary this role's sandbox gets: only a role that may use local ports has one, and
        only when the factory's Python can be made readable for `browser run` without opening the home folder."""
        if not (self.enabled and self.local_ports(role)):
            return None
        status = self.browser_status()
        return status.binary if status and not status.warning else None

    def browser_status(self) -> BrowserStatus | None:
        """Whether the roles in `[sandbox] loopback` get a headless browser, and why not; None when the sandbox is off
        or no role is in `loopback`. No browser at all is "missing"; one that `browser run` can't be given the
        factory's Python for is "withheld"."""
        if not (self.enabled and self.loopback):
            return None
        browser = find_browser(self.browser_setting)
        if not browser:
            return BrowserStatus("missing", self.loopback, reason=MISSING_REASON, remedy=MISSING_REMEDY)
        folders, unsafe = python_reads()
        if not folders:
            return BrowserStatus("withheld", self.loopback, reason=unsafe, remedy=WITHHELD_REMEDY)
        return BrowserStatus("available", self.loopback, binary=browser)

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
            # `browser run` needs a Python inside the sandbox: the factory's own, which may live in the home folder.
            python = Path(sys.executable).resolve()
            reads += [browser.parent, *python_reads()[0]]
            script = self.browser_command(job_dir)
            script.parent.mkdir(parents=True, exist_ok=True)
            driver = script.parent / "browser_driver.py"
            driver.write_text(browser_driver())
            script.write_text(BROWSER_SCRIPT.format(browser=shlex.quote(str(browser)), flags=" ".join(BROWSER_FLAGS),
                                                    seconds=BROWSER_SECONDS, python=shlex.quote(str(python)),
                                                    driver=shlex.quote(str(driver))))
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
