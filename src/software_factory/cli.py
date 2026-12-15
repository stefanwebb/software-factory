"""`factory` command line: init, serve (--foreground), stop, menubar, add, remove, repos, status, replay, doctor,
vscode, token."""

from __future__ import annotations

import argparse
import contextlib
import errno
import getpass
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__, costs, denials, machine, roles, tailnet, vsix
from .config import (MIN_WATCH_INTERVAL, Config, ConfigError, Paths, check_claude_extra_args, check_escalate_paths,
                     check_forbidden_paths, check_watch_interval, find_repo, load)
from .roles import ROLES
from .sandbox import Sandbox

if TYPE_CHECKING:
    from .store import Store

GITIGNORE = ("/factory/jobs/", "/factory/replays/", "/factory/queue-order.json", "/factory/auto-refresh.json",
             "/.worktrees/")
LABELS = {
    "queue": ("5319E7", "Build this with the software factory"),
    "needs_info": ("FBCA04", "The software factory asked the author a question"),
    "needs_human": ("D93F0B", "The software factory needs a human decision"),
    "approved": ("0E8A16", "The software factory approved this; a human merges it"),
}
SERVE_WAIT = 30.0  # how long a second `factory serve` waits for the lock's holder to answer
SERVE_POLL = 0.25
BACKGROUND_WAIT = 30.0  # how long `factory serve --background` waits for its server to answer
BACKGROUND_KILL_WAIT = 5.0  # how long a background server that didn't start gets to end before SIGKILL
STOP_WAIT = 30.0  # how long `factory stop` waits; more than the server's own 15 s wait for its steps to end
MENUBAR_STOP_WAIT = 5.0  # how long `factory stop` waits for the menu bar icon to quit
LOG_TAIL = 20  # lines of server.log printed when a background start fails


def _out(cmd: list[str], cwd: Path) -> str | None:
    try:
        res = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout.strip() if res.returncode == 0 else None


def detect_base(repo: Path) -> str:
    ref = _out(["git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], repo)
    if ref:
        return ref.removeprefix("origin/")
    info = _out(["gh", "repo", "view", "--json", "defaultBranchRef"], repo)
    if info and (name := (json.loads(info).get("defaultBranchRef") or {}).get("name")):
        return name
    # An empty GitHub repo has no default branch yet: use the local one.
    return _out(["git", "branch", "--show-current"], repo) or "main"


def detect_checks(repo: Path) -> list[str]:
    """A first guess at the repo's checks, for the CI workflow `factory init` writes."""
    cmds: list[str] = []
    if (repo / "pyproject.toml").exists():
        text = (repo / "pyproject.toml").read_text()
        runner = "uv run" if (repo / "uv.lock").exists() else "python -m"
        if (repo / "uv.lock").exists():
            cmds.append("uv sync --frozen --quiet")
        if "ruff" in text:
            cmds.append(f"{runner} ruff check .")
        if "mypy" in text:
            cmds.append(f"{runner} mypy .")
        if "pytest" in text or (repo / "tests").exists():
            cmds.append(f"{runner} pytest -q")
    if (repo / "package.json").exists():
        scripts = json.loads((repo / "package.json").read_text()).get("scripts", {})
        cmds.append("npm ci --prefer-offline --no-audit --no-fund" if (repo / "package-lock.json").exists()
                    else "npm install --no-audit --no-fund")
        for name in ("lint", "typecheck", "test", "build"):
            if name in scripts:
                cmds.append(f"npm run {name}" + (" -- --run" if name == "test" and "vitest" in scripts[name] else ""))
    if (repo / "Cargo.toml").exists():
        cmds += ["cargo build --quiet", "cargo test --quiet"]
    if (repo / "go.mod").exists():
        cmds += ["go vet ./...", "go test ./..."]
    if not cmds and (repo / "Makefile").exists() and re.search(r"^test:", (repo / "Makefile").read_text(), re.M):
        cmds.append("make test")
    return cmds


# What a runner needs before a repo's commands work, by the file that says the repo uses it.
CI_SETUP = (
    ("uv.lock", ["- uses: astral-sh/setup-uv@v10.4.2"]),
    ("package.json", ["- uses: actions/setup-node@v7", "  with:", "    node-version: lts/*"]),
    ("go.mod", ["- uses: actions/setup-go@v7", "  with:", "    go-version-file: go.mod"]),
)


def ci_workflow(repo: Path, base: str, cmds: list[str]) -> str:
    """A starter .github/workflows/ci.yml: one job that runs the detected checks on every pull request."""
    template = resources.files("software_factory").joinpath("templates/ci.yml").read_text()
    steps = [line for marker, lines in CI_SETUP if (repo / marker).exists() for line in lines]
    if (repo / "pyproject.toml").exists() and not (repo / "uv.lock").exists():
        steps += ["- uses: actions/setup-python@v7", "  with:", '    python-version: "3.x"',
                  "- run: python -m pip install -e ."]
    if cmds:
        steps += [f"- run: {cmd}" for cmd in cmds]
    else:
        steps += ["- run: |", '    echo "No checks yet: add this repo\'s test, lint, typecheck and build commands." >&2',
                  "    exit 1"]
    return (template.replace("{{BASE}}", base)
            .replace("{{STEPS}}", "\n".join(f"      {line}" for line in steps)))


def workflow_files(paths: Paths) -> list[Path]:
    """The repo's GitHub Actions workflows."""
    return sorted(p for p in paths.workflows.glob("*.y*ml") if p.is_file()) if paths.workflows.is_dir() else []


def cmd_init(args: argparse.Namespace) -> int:
    repo = find_repo()
    paths = Paths(repo)
    paths.factory.mkdir(exist_ok=True)
    wrote = []
    base = detect_base(repo)

    if paths.config.exists() and not args.force:
        print(f"keep   {paths.config.relative_to(repo)} (exists; --force to overwrite)")
    else:
        text = resources.files("software_factory").joinpath("templates/config.toml").read_text()
        text = re.sub(r'^base_branch = ".*"$', f'base_branch = "{base}"', text, count=1, flags=re.M)
        paths.config.write_text(text)
        wrote.append(paths.config)

    # The repo's checks run on its pull requests. One that already has workflows keeps them, whatever --force says.
    if workflow_files(paths):
        print(f"keep   {paths.workflows.relative_to(repo)}/ (has workflows; the factory waits for the checks "
              "they report on a PR)")
    else:
        paths.workflows.mkdir(parents=True, exist_ok=True)
        (paths.workflows / "ci.yml").write_text(ci_workflow(repo, base, detect_checks(repo)))
        wrote.append(paths.workflows / "ci.yml")

    if args.agents:
        paths.agents.mkdir(exist_ok=True)
        for name in ("_common", *ROLES):
            target = paths.agents / f"{name}.md"
            if target.exists() and not args.force:
                print(f"keep   {target.relative_to(repo)}")
                continue
            target.write_text(resources.files("software_factory").joinpath(f"prompts/{name}.md").read_text())
            wrote.append(target)

    gitignore = repo / ".gitignore"
    existing = gitignore.read_text().splitlines() if gitignore.exists() else []
    missing = [line for line in GITIGNORE if line not in existing]
    if missing:
        with gitignore.open("a") as f:
            if existing and existing[-1].strip():
                f.write("\n")
            f.write("# software factory runtime state\n" + "\n".join(missing) + "\n")
        wrote.append(gitignore)

    for path in wrote:
        print(f"wrote  {path.relative_to(repo)}")

    if not args.no_labels:
        config = load(repo)
        for key, (color, desc) in LABELS.items():
            name = config.labels[key]
            res = subprocess.run(["gh", "label", "create", name, "--color", color, "--description", desc, "--force"],
                                 cwd=repo, capture_output=True, text=True)
            print(f"label  {name}: {'ok' if res.returncode == 0 else res.stderr.strip()}")

    print("\nNext:\n"
          "  1. Check .github/workflows/ runs this repo's real lint, type checks and tests on pull requests:\n"
          "     the factory merges a PR only after its checks pass ([ci] in config.toml).\n"
          "  2. Review factory/config.toml (models, concurrency, builder_bash permissions).\n"
          "  3. Commit factory/, .github/workflows/ and .gitignore, and push them to the base branch.\n"
          "  4. Agents run sandboxed ([sandbox] in config.toml). Install the runtime with\n"
          "     `npm install -g @anthropic-ai/sandbox-runtime`, run `claude setup-token`, and save\n"
          "     the token with `factory token`. Then check everything with: factory doctor\n"
          "  5. Label an issue `factory`, then run: factory serve")
    listed, added = machine.add(repo)
    print(f"\n{'Added' if added else 'Already on'} this machine's list of repositories as `{listed.name}`. "
          "One `factory serve` serves every repository on it.")
    return 0


def resolve_watch(flag: str | None, config: Config) -> int:
    """The watch interval: `--watch N` wins, a bare `--watch` uses the config's or 60, no flag uses the config's."""
    if flag is None:
        return config.watch_interval
    if flag == "":
        return config.watch_interval or 60
    try:
        value = int(flag)
    except ValueError:
        raise ConfigError(f"[watch] interval must be 0 (off) or at least {MIN_WATCH_INTERVAL} seconds, "
                          f"got {flag}") from None
    return check_watch_interval(value)


def _local(port: int, path: str, *, post: bool = False) -> dict | None:
    """Ask the factory server on this machine, if there is one. None when nothing answers as one."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=b"{}" if post else None,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=3) as response:
            data = json.loads(response.read())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def running_server(port: int) -> dict | None:
    """The factory server already listening on `port`, as its /api/ping answer; None if there isn't one."""
    answer = _local(port, "/api/ping")
    return answer if answer and answer.get("app") == "software-factory" else None


def tell_server() -> None:
    """After the list changed: have a running server re-read it, so nothing needs restarting."""
    port = machine.settings()["server"]["port"]
    if running_server(port) and _local(port, "/api/repos/sync", post=True) is not None:
        print("The running server picked up the change.")


def print_shared(name: str, users: tuple[str, ...], flush: bool = False) -> None:
    print(f"  https://{name}/ (on your tailnet)", flush=flush)
    if users:
        print(f"  only the {len(users)} logins in [server] tailnet_users can use this page; "
              "tagged devices (no user login) are let through", flush=flush)
        return
    print("  warning: anyone your tailnet lets reach this machine can use this page; "
          "it has no login of its own", flush=flush)
    print("  set [server] tailnet_users in config.toml to allow only listed Tailscale logins", flush=flush)


def cmd_serve(args: argparse.Namespace) -> int:
    if args.lock_fd is not None:  # started by `serve --background`, which may have run with SIGINT ignored
        signal.signal(signal.SIGINT, signal.default_int_handler)
    settings = machine.settings()
    users = machine.tailnet_users()  # a bad value stops here, before anything starts
    host = args.host or settings["server"]["host"]
    port = args.port or settings["server"]["port"]
    if args.watch:
        resolve_watch(args.watch, None)  # a bad interval is refused before anything starts

    # Started inside a repository (or with --repo), it puts that repository on the list first.
    here = Path(args.repo) if args.repo else None
    try:
        root = find_repo(here)
    except ConfigError:
        if args.repo:
            raise
        root = None
    if root and (args.repo or Paths(root).config.exists()):
        repo, added = machine.add(root)
        if added:
            print(f"Added {repo.name} ({repo.path}) to this machine's list.")

    # Detached by default; the child it starts (--lock-fd) runs in the foreground, and never starts an icon.
    background = not args.foreground and args.lock_fd is None
    icon = not args.no_menubar and args.lock_fd is None
    remote = host not in ("127.0.0.1", "localhost", "::1")
    url = f"http://{host if remote else 'localhost'}:{port}/"
    # The machine's lock, taken before any repository loads: a second server starting up would mark the
    # first one's running jobs as interrupted. A background server's starter took it and passed it on.
    if args.lock_fd is not None:
        fd = args.lock_fd
        os.set_inheritable(fd, False)  # its own children (agents, tailscale) never keep it
    else:
        fd = machine.lock_server()
    if fd is None:
        return _wait_for_holder(args, icon)
    # The flags as given, so the menu bar icon can start the server again the same way after an update.
    flags = {"host": args.host, "port": args.port, "tailnet": bool(args.tailnet), "watch": args.watch}
    try:
        if background:  # no pid yet: a `factory stop` meanwhile mustn't signal an older server's
            machine.write_server(fd, {"host": host, "port": port, "url": url, "flags": flags})
        else:
            machine.write_server(fd, {"pid": os.getpid(), "host": host, "port": port, "url": url, "flags": flags})
        if running_server(port):  # a server from before the lock, which doesn't take it
            return _already_running(port, url, args, icon)
        if _port_in_use(host, port):
            print(f"factory: {host}:{port} is already in use by another program; stop it or choose another --port",
                  file=sys.stderr)
            return 1
        if not background:
            return _serve(args, host, port, url, remote, settings, users, icon)
        proc = _spawn_background(args, fd)
    finally:
        machine.unlock_server(fd)  # once the child runs, only it holds the lock
    code = _await_background(proc, args, port, url)
    if code == 0 and icon:
        _start_menubar()
    return code


def _start_menubar() -> None:
    """Start the menu bar icon once the server answers, unless one runs already; say why when none can run here."""
    from . import menubar
    if (why := menubar.unavailable()) is not None:
        print(why)
        return
    if menubar.launch() != 0:
        print("factory: warning: the server is running, but the menu bar icon didn't start; try `factory menubar`",
              file=sys.stderr)


def _menubar_when_up(port: int, done: threading.Event) -> None:
    """A foreground server's icon: started once the server answers, never if it stops first or takes too long."""
    deadline = time.monotonic() + BACKGROUND_WAIT
    while not done.is_set() and time.monotonic() < deadline:
        if running_server(port):
            _start_menubar()
            return
        done.wait(SERVE_POLL)


def _child_argv(args: argparse.Namespace, fd: int) -> list[str]:
    """The background server's command line: the flags given here, so its Settings view says what they override."""
    argv = [sys.executable, "-m", "software_factory.cli", "serve"]
    if args.repo:
        argv += ["--repo", str(Path(args.repo).resolve())]
    if args.host is not None:
        argv += ["--host", args.host]
    if args.port is not None:
        argv += ["--port", str(args.port)]
    if args.watch is not None:
        argv.append(f"--watch={args.watch}")
    if args.tailnet:
        argv.append("--tailnet")
    return argv + ["--lock-fd", str(fd)]


def _spawn_background(args: argparse.Namespace, fd: int) -> subprocess.Popen:
    """Start the server in its own session, writing to a new server.log, and hand it the locked descriptor.
    Called only while holding the lock, so a start that lost the race never moves the running server's log."""
    log = os.open(machine.rotate_log(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND, 0o600)
    try:
        return subprocess.Popen(_child_argv(args, fd), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                close_fds=True, pass_fds=(fd,), start_new_session=True, cwd=os.getcwd(),
                                env={**os.environ, "PYTHONUNBUFFERED": "1"})
    finally:
        os.close(log)


def _await_background(proc: subprocess.Popen, args: argparse.Namespace, port: int, url: str) -> int:
    log = machine.log_path()
    deadline = time.monotonic() + BACKGROUND_WAIT
    while True:
        if running_server(port):
            print(f"The factory server is running in the background:\n  {url}\n  log: {log}\n"
                  "Stop it with `factory stop`.")
            if args.open:
                webbrowser.open(url)
            return 0
        if (code := proc.poll()) is not None:
            reason = f"it exited with status {code}"
            break
        if time.monotonic() >= deadline:
            reason = f"it didn't answer on port {port} within {BACKGROUND_WAIT:g} seconds"
            break
        time.sleep(SERVE_POLL)
    _end_child(proc)
    print(f"factory: the background server didn't start ({reason}); the end of {log}:", file=sys.stderr)
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_TAIL:]
    except OSError:
        lines = []
    for line in lines:
        print(f"  {line}", file=sys.stderr)
    return 1


def _end_child(proc: subprocess.Popen) -> None:
    """End a background server that didn't start, and whatever it started: its own process group, nothing else."""
    if proc.poll() is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(BACKGROUND_KILL_WAIT)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def _lock_free() -> bool:
    fd = machine.lock_server()
    if fd is None:
        return False
    machine.unlock_server(fd)
    return True


def _running_jobs(port: object) -> int | None:
    """How many jobs the server on `port` has a step running for; None when it can't tell."""
    if not isinstance(port, int) or isinstance(port, bool):
        return None
    state = _local(port, "/api/state")
    try:
        return sum(1 for repo in state["repos"] if repo["state"] is not None
                   for job in repo["state"]["jobs"] if job["active"] is True)
    except (TypeError, KeyError):
        return None


def cmd_stop(args: argparse.Namespace) -> int:
    if _lock_free():  # never signal the pid a stale lock file names
        port = machine.settings()["server"]["port"]
        if running_server(port):
            print(f"factory: a factory server answers on port {port} but doesn't hold the machine's lock "
                  "(an older version); stop it where it was started", file=sys.stderr)
            return 1
        print("No factory server is running on this machine.")
        return 0
    info = machine.read_server() or {}
    pid = info.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        print(f"factory: the factory server holding {machine.lock_path()} is still starting; try again in a moment",
              file=sys.stderr)
        return 1
    jobs = _running_jobs(info.get("port"))
    if jobs is None or jobs > 0:
        print("Couldn't tell whether jobs are running; stopping the server cancels any running steps." if jobs is None
              else f"{jobs} job(s) are running; stopping the server cancels their steps, and you can resume them later.")
        if not args.yes:
            if not sys.stdin.isatty():
                print("factory: not stopped; run `factory stop --yes` to stop it anyway", file=sys.stderr)
                return 1
            try:
                answer = input("Stop the factory server? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                print("Not stopped.")
                return 1
    print(f"Stopping the factory server (pid {pid})…", flush=True)
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGINT)
    deadline = time.monotonic() + STOP_WAIT
    while True:
        if _lock_free():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                print("The factory server has stopped.")
                if not args.keep_menubar:
                    _end_menubar()
                return 0
            except PermissionError:
                pass
        if time.monotonic() >= deadline:
            break
        time.sleep(SERVE_POLL)
    print(f"factory: the factory server (pid {pid}) hasn't stopped after {STOP_WAIT:g} seconds; "
          "it may still be finishing its running steps", file=sys.stderr)
    return 1


def _end_menubar() -> None:
    """After the server stopped: end the menu bar icon holding menubar.lock, if one does. Never signals the pid of a
    lock nobody holds; whatever happens, `factory stop` has done its job. `_serve` calls it too, on its way out
    after the Settings page shut the server down (POST /api/shutdown)."""
    fd = machine.lock_menubar()
    if fd is not None:  # no icon is running
        os.close(fd)
        return
    pid = (machine.read_menubar() or {}).get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1 or pid == os.getpid():
        print("factory: warning: couldn't end the menu bar icon (it is still starting); "
              "choose Quit Factory in its menu", file=sys.stderr)
        return
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + MENUBAR_STOP_WAIT
    while True:
        if (fd := machine.lock_menubar()) is not None:
            os.close(fd)
            print("The menu bar icon has quit.")
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(SERVE_POLL)
    print(f"factory: warning: the menu bar icon (pid {pid}) hasn't quit; choose Quit Factory in its menu",
          file=sys.stderr)


def _already_running(port: int, url: str, args: argparse.Namespace, icon: bool) -> int:
    _local(port, "/api/repos/sync", post=True)
    print(f"The factory is already running on this machine:\n  {url}")
    if args.tailnet:
        print("  --tailnet doesn't change the running server; stop it and start it again with "
              "`factory serve --tailnet` to share it on your tailnet.")
    if args.open:
        webbrowser.open(url)
    if icon:
        _start_menubar()
    return 0


def _wait_for_holder(args: argparse.Namespace, icon: bool) -> int:
    """Another process holds the server lock: wait for it to answer, then hand over to it."""
    deadline = time.monotonic() + SERVE_WAIT
    said = False
    port = None
    while True:
        info = machine.read_server() or {}
        if isinstance(info.get("port"), int) and not isinstance(info.get("port"), bool):
            port = info["port"]
            if running_server(port):
                url = info.get("url")
                return _already_running(port, url if isinstance(url, str) else f"http://localhost:{port}/", args, icon)
        if time.monotonic() >= deadline:
            break
        if not said:
            print("Another factory server is starting on this machine; waiting for it to answer…", flush=True)
            said = True
        time.sleep(SERVE_POLL)
    where = f"didn't answer on port {port}" if port is not None else "didn't say which port it uses"
    print(f"factory: the factory server holding {machine.lock_path()} {where}", file=sys.stderr)
    return 1


def _port_in_use(host: str, port: int) -> bool:
    """Whether another program already listens on (host, port). Other bind errors are left to uvicorn."""
    try:
        family = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][0]
    except OSError:
        return False
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
    except OSError as e:
        return e.errno == errno.EADDRINUSE
    return False


def _serve(args: argparse.Namespace, host: str, port: int, url: str, remote: bool,
           settings: dict, users: tuple[str, ...], icon: bool) -> int:
    import uvicorn

    from .hub import Hub, usable
    from .server import create_app

    share, not_shared, app = None, None, None
    done = threading.Event()
    if icon:  # the server never waits for it
        threading.Thread(target=_menubar_when_up, args=(port, done), daemon=True, name="menubar-start").start()
    if args.tailnet:
        try:
            share = tailnet.start(port)
        except tailnet.Unavailable as e:
            not_shared = str(e)

    try:
        listed = machine.repos()
        print(f"Software factory\n  {url}")
        shared = bool(share and (share.shared or not share.proc))
        said = share.output_lines() if share and not shared else []
        if shared:
            print_shared(share.name, users)
        elif share and said:
            print("  tailnet: not shared yet:")
            for line in said:
                print(f"    {line}")
        elif share:
            print("  tailnet: not shared yet: tailscale serve hasn't said it's serving")
        elif not_shared:
            print(f"  tailnet: not shared: {not_shared}")
        if not listed:
            print("  no repositories yet: run `factory init` or `factory add` in one")
        for r in listed:
            try:
                config = usable(r)
                print(f"  serving {r.name} ({r.path})")
                if (status := Sandbox(config).browser_status()) and status.warning:
                    print(f"  warning: {r.name}: {status.message}")
            except ConfigError as e:
                print(f"factory: {r.name} can't be served: {e}", file=sys.stderr)
        if args.watch == "0":
            print("  auto-refresh off for every repository")
        elif args.watch is not None:
            print("  auto-refresh on for every repository" + (f" (every {args.watch}s)" if args.watch else ""))
        hub = Hub(watch=(lambda config: resolve_watch(args.watch, config)) if args.watch is not None else None,
                  url=url, notify=bool(settings["notify"]["native"]))
        app = create_app(hub)
        app.state.allow_remote = remote
        app.state.tailnet_locked = bool(share)  # settings stay read-only while a share exists, even a pending one
        app.state.tailnet_host = share.name if shared else None
        app.state.tailnet_users = users  # read once: a change needs a restart
        # The page shows where sharing stands (hub.tailnet) as a banner, since a page opened later misses notices.
        if share and not shared:
            hub.set_tailnet({"state": "pending", "lines": said})
            hub.announce("Not shared on your tailnet yet" + (f". Tailscale says: {' '.join(said)}" if said else
                                                             ": tailscale serve hasn't said it's serving"), "error")
        elif share:
            hub.set_tailnet({"state": "shared", "url": f"https://{share.name}/"})
        if share:
            def on_shared() -> None:
                print_shared(share.name, users, flush=True)
                app.state.tailnet_host = share.name
                hub.set_tailnet({"state": "shared", "url": f"https://{share.name}/"})
                hub.announce(f"Shared on your tailnet: https://{share.name}/")

            def on_ended(reason: str) -> None:
                print(f"  tailnet: not shared: tailscale serve stopped: {reason}", flush=True)
                app.state.tailnet_host = None
                hub.set_tailnet({"state": "stopped", "reason": reason})
                hub.announce(f"Not shared on your tailnet any more: tailscale serve stopped: {reason}", "error")

            def on_refused(reason: str) -> None:
                print(f"  tailnet: not shared: {reason}", flush=True)
                app.state.tailnet_host = None
                hub.set_tailnet({"state": "refused", "reason": reason})
                hub.announce(f"Not shared on your tailnet: {reason}", "error")

            share.watch(on_shared, on_ended, on_refused)
        app.state.flags = {"host": args.host, "port": args.port}  # the Settings view says what they override
        if args.open:
            webbrowser.open(url)
        # An open page holds its event stream for as long as it likes; without a limit, stopping the server
        # (Ctrl+C, or a restart to pick up an upgrade) would wait for every page and app window to close.
        uvicorn.run(app, host=host, port=port, log_level="info", timeout_graceful_shutdown=3)
    finally:
        done.set()
        if share:
            share.stop()
        # Shut down from the Settings page: the icon ends too, as with `factory stop`, before server.lock is released.
        # A crash or Ctrl-C leaves it running.
        if app is not None and getattr(app.state, "stopping", False):
            try:
                _end_menubar()
            except Exception as e:  # noqa: BLE001
                print(f"factory: warning: couldn't end the menu bar icon: {e}", file=sys.stderr)
    return 0


def cmd_menubar(args: argparse.Namespace) -> int:
    from . import menubar
    return menubar.command()


def cmd_add(args: argparse.Namespace) -> int:
    repo, added = machine.add(Path(args.path) if args.path else None)
    print(f"{'Added' if added else 'Already listed:'} {repo.name} ({repo.path})")
    if added:
        tell_server()
    return 0


def cmd_remove(args: argparse.Namespace) -> int:
    repo = machine.remove(args.name)
    print(f"Removed {repo.name} ({repo.path}) from the list. Its factory/ folder and jobs are untouched.")
    tell_server()
    return 0


def _call(port: int, method: str, path: str, body: dict | None = None, *, token: str | None = None) -> tuple[int, dict]:
    """(status, JSON answer) from the factory server on this machine. Raises OSError when nothing answers."""
    headers = {"Content-Type": "application/json"}
    if token:
        headers[machine.LOCAL_TOKEN_HEADER] = token
    data = None if method == "GET" else json.dumps(body or {}).encode()
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as e:
        try:
            answer = json.loads(e.read())
        except ValueError:
            answer = {}
        return e.code, answer if isinstance(answer, dict) else {}


def _merge_place(entry: dict) -> str:
    position = entry.get("merge_position")
    if position == 0:
        return "its turn to merge now"
    if isinstance(position, int):
        return f"number {position} in line to merge"
    return entry.get("status", "?")


def cmd_queue_pr(args: argparse.Namespace) -> int:
    """Put a pull request made outside the factory in this repository's merge queue, through the running server."""
    root = find_repo(Path(args.repo) if args.repo else None)
    listed = next((r for r in machine.repos() if r.path == root), None)
    if listed is None:
        print(f"factory: {root} isn't on this machine's list; run `factory add` there first", file=sys.stderr)
        return 2
    info = machine.read_server() or {}  # where the running server says it listens; else the configured port
    port = info.get("port")
    if not isinstance(port, int) or isinstance(port, bool):
        port = machine.settings()["server"]["port"]
    if not running_server(port):
        print(f"factory: no factory server is running on port {port}; start it with `factory serve`", file=sys.stderr)
        return 2
    n, path = args.number, f"/api/repos/{listed.name}/outside-prs"
    try:
        if args.remove:
            status, answer = _call(port, "POST", f"{path}/{n}/remove")
        else:
            status, answer = _call(port, "POST", path, {"pr": n}, token=machine.local_token())
    except OSError as e:
        print(f"factory: the server on port {port} didn't answer: {e}", file=sys.stderr)
        return 2
    if status != 200:
        print(f"factory: {answer.get('error') or f'the server answered {status}'}", file=sys.stderr)
        return 1
    if args.remove:
        print(f"Took PR #{n} out of {listed.name}'s merge queue.")
        return 0
    print(f"PR #{n} is in {listed.name}'s merge queue ({_merge_place(answer)}).", flush=True)
    return _wait_outside(port, f"{path}/{n}", n) if args.wait else 0


def _wait_outside(port: int, path: str, n: int) -> int:
    """Follow a queued outside pull request until it merges (0) or leaves the queue another way (1)."""
    poll = float(os.environ.get("FACTORY_QUEUE_POLL") or 5)
    said = None
    while True:
        try:
            status, entry = _call(port, "GET", path)
        except OSError as e:
            print(f"factory: lost the server on port {port}: {e}", file=sys.stderr)
            return 2
        if status != 200:
            print(f"factory: {entry.get('error') or f'the server answered {status}'}", file=sys.stderr)
            return 1
        state = entry.get("status")
        if state == "merged":
            print(f"Merged PR #{n}.")
            return 0
        if state == "needs-you":
            print(f"factory: PR #{n} needs you: {entry.get('problem')}", file=sys.stderr)
            return 1
        if state == "removed":
            print(f"factory: PR #{n} was taken out of the merge queue", file=sys.stderr)
            return 1
        phase = {"sync": "bringing in the base branch", "checks": "waiting for the checks"}.get(entry.get("merge_phase"))
        now_saying = f"merging: {phase}" if phase else _merge_place(entry)
        if now_saying != said:
            print(f"PR #{n}: {now_saying}", flush=True)
            said = now_saying
        time.sleep(poll)


def cmd_repos(args: argparse.Namespace) -> int:
    listed = machine.repos()
    if not listed:
        print("no repositories listed; run `factory init` or `factory add` in one")
        return 0
    width = max(len(r.name) for r in listed)
    for r in listed:
        note = "" if Paths(r.path).config.exists() else "  (no factory/config.toml there)"
        print(f"{r.name.ljust(width)}  {r.path}{note}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from .store import Store

    config = load(find_repo(Path(args.repo) if args.repo else None))
    store = Store(config)
    store.load_all()
    if args.denials:
        return _print_denials(config, store)
    rows = [("job", "issue", "stage", "round", "pr", "tokens", "cost")]
    total = 0.0
    for job in store.jobs.values():
        t = costs.totals(job)
        total += t["cost_usd"]
        rows.append((job["id"], f"#{job['issue']}", job["stage"] + (" (error)" if job.get("error") else ""),
                     str(job["round"]), f"#{job['pr']}" if job["pr"] else "-",
                     f"{sum(t[k] for k in costs.FIELDS):,}", f"${t['cost_usd']:.2f}"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    print(f"total ${total:.2f} API-equivalent")
    return 0


def _plain(text: object) -> str:
    """Text safe for a terminal: control characters (newlines, ESC, ...) become spaces."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(text))


def _print_denials(config: Config, store: Store) -> int:
    mode = config["permissions"].get("mode", "auto")
    groups = denials.aggregate(store.jobs.values(), mode, denials.rules(config), Sandbox(config).secrets())
    if not groups:
        print("no denials recorded")
        return 0
    rows = [("count", "jobs", "kind", "pattern", "roles", "example")]
    for g in groups:
        example = _plain(g["example"])
        rows.append((str(g["count"]), str(g["jobs"]), _plain(g["kind"]), _plain(g["pattern"]),
                     _plain(",".join(g["roles"])), example if len(example) <= 60 else example[:59] + "…"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    for g in groups:
        if g["suggestion"]:
            print(f"suggest: {_plain(g['pattern'])} → {_plain(g['suggestion'])}")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    import asyncio
    import logging

    from .replay import run_replay
    from .store import Refused

    config = load(find_repo(Path(args.repo) if args.repo else None))
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    log = logging.getLogger("software_factory")
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        result = asyncio.run(run_replay(config, args.job_id))
    except Refused as e:
        print(f"factory: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("factory: replay cancelled; its report.md is in factory/replays/", file=sys.stderr)
        return 130
    finally:
        log.removeHandler(handler)
    print(result.report, end="")
    return result.exit_code


def cmd_vscode(args: argparse.Namespace) -> int:
    """Build the VS Code extension from this factory's copy and install it with `code --install-extension`."""
    if args.code:
        code, _ = vsix.find_code(args.code, None)
        if code is None:
            print(f"factory: --code {args.code} isn't an executable file", file=sys.stderr)
            return 1
    else:
        code, looked = vsix.find_code(None, os.environ.get("PATH"))
        if code is None:
            print("factory: couldn't find VS Code's `code` command. Looked on PATH and in:\n"
                  + "".join(f"  {p}\n" for p in looked if p != "PATH")
                  + "For another editor, such as VS Code Insiders or VSCodium, pass --code /path/to/code",
                  file=sys.stderr)
            return 1
    src = vsix.source_dir()
    if src is None:
        print("factory: the factory's copy of the VS Code extension wasn't found in "
              + " or ".join(str(p) for p in vsix.candidates()), file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        package = vsix.build(src, Path(tmp))
        fp = package.stem.removeprefix("software-factory-")
        try:
            result = subprocess.run([code, "--install-extension", str(package), "--force"],
                                    capture_output=True, text=True)
            output, failure = result.stdout + result.stderr, f"exit status {result.returncode}"
            failed = result.returncode != 0
        except OSError as e:
            output, failure, failed = "", str(e), True
    if failed:
        if output:
            sys.stderr.write(output if output.endswith("\n") else output + "\n")
        last = next((line.strip() for line in reversed(output.splitlines()) if line.strip()), failure)
        print(f"factory: {code} --install-extension failed: {last}", file=sys.stderr)
        return 1
    print(f"Installed the Software Factory extension (build {fp}) with {code}.")
    print("Open VS Code windows pick it up after Developer: Reload Window.")
    return 0


def _extension_line() -> str:
    """doctor's line about the VS Code extension installed in ~/.vscode/extensions."""
    src = vsix.source_dir()
    if src is None:
        return "note  VS Code extension: the factory's copy of its files wasn't found"
    fp = vsix.fingerprint(src)
    state = vsix.installed_state(Path.home(), fp)
    if state == "up to date":
        return f"ok    VS Code extension: up to date (build {fp})"
    if state == "out of date":
        return "note  VS Code extension: out of date; run `factory vscode` to update it"
    return "note  VS Code extension: not installed; `factory vscode` installs it"


def cmd_doctor(args: argparse.Namespace) -> int:
    repo = find_repo(Path(args.repo) if args.repo else None)
    ok = True

    def check(label: str, passed: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= passed
        print(f"{'ok  ' if passed else 'FAIL'}  {label}{': ' + detail if detail else ''}")

    try:
        config = load(repo)
        check("factory/config.toml", True)
    except ConfigError as e:
        check("factory/config.toml", False, str(e))
        return 1
    try:
        patterns = check_escalate_paths(config.data.get("escalate_paths", []))
        check("escalate_paths", True, f"{len(patterns)} pattern(s)" if patterns else "off (empty list)")
    except ConfigError as e:
        check("escalate_paths", False, str(e))
    try:
        patterns = check_forbidden_paths(config.data.get("forbidden_paths", []))
        check("forbidden_paths", True, f"{len(patterns)} pattern(s)" if patterns else "off (empty list)")
    except ConfigError as e:
        check("forbidden_paths", False, str(e))
    try:
        extra = check_claude_extra_args(config["claude"].get("extra_args", []))
        check("[claude] extra_args", True, " ".join(extra) or "none")
    except ConfigError as e:
        check("[claude] extra_args", False, str(e))
    try:
        check("sync_checkout", True, "fast-forwards the checkout's base branch" if config.sync_checkout
              else "off: intake only fetches")
    except ConfigError as e:
        check("sync_checkout", False, str(e))
    claude = _out([config["claude"]["binary"], "--version"], repo)
    check("claude CLI", claude is not None, claude or "not found")
    check("gh authenticated", _out(["gh", "auth", "status"], repo) is not None)
    remote = _out(["git", "remote", "get-url", "origin"], repo)
    check("git origin", remote is not None, remote or "no origin remote")
    check(f"origin/{config.base} exists",
          _out(["git", "ls-remote", "--exit-code", "--heads", "origin", config.base], repo) is not None)
    try:
        ci = config.ci
        workflows = workflow_files(config.paths)
        if not ci["required"]:
            check("[ci] PR checks", True, "not required: PRs merge without waiting for checks")
        else:
            check("[ci] PR checks", True, f"required; {len(workflows)} workflow(s) in .github/workflows/"
                  + (f"; waits for {len(ci['wait_for'])} named check(s)" if ci["wait_for"] else ""))
            if not workflows:
                print("note  .github/workflows/ has no workflow: unless another service reports checks on this "
                      "repo's PRs, every merge will stop for a human (`factory init` writes a starter workflow, "
                      "or set [ci] required = false)")
        check("[merge] fix_attempts", True, str(config.merge_fix_attempts))
    except ConfigError as e:
        check("[ci] / [merge]", False, str(e))
    ignored = _out(["git", "check-ignore", "factory/jobs/x", "factory/replays/x", "factory/queue-order.json",
                    "factory/auto-refresh.json", ".worktrees/x"], repo)
    check("runtime state gitignored", bool(ignored) and len(ignored.splitlines()) == 5)
    print(_extension_line())
    mcp = config.data.get("mcp", {})
    if mcp.get("config") or mcp.get("tools"):
        try:
            given = {role: roles.agent_spec(config, role, "-", config.paths.repo).mcp_hosts for role in ROLES
                     if roles.mcp_tools(config, role)}
            check("[mcp] config", True, "; ".join(f"{r}: {', '.join(roles.mcp_tools(config, r))}"
                                                   + (f" (hosts {', '.join(h)})" if h else "") for r, h in given.items())
                  or "no role is given MCP tools")
        except ConfigError as e:
            check("[mcp] config", False, str(e))
    sandbox = Sandbox(config)
    if sandbox.enabled:
        found = shutil.which(sandbox.binary)
        version = _out([sandbox.binary, "--version"], repo) if found else None
        check("sandbox runtime", found is not None, version or f"`{sandbox.binary}` not found; "
                                                          "npm install -g @anthropic-ai/sandbox-runtime")
        creds = sandbox.credentials()
        check("agents' Claude login", bool(creds), next(iter(creds), "") or
              f"run `claude setup-token`, then `factory token` (saves to {sandbox.token_file})")
        if found:
            with tempfile.TemporaryDirectory() as tmp:
                sandbox.self_test(Path(tmp), check)
        if sandbox.loopback:
            unknown = [r for r in sandbox.loopback if r not in ROLES and not r.startswith("reviewer-")]
            check("[sandbox] loopback roles", not unknown, f"unknown: {', '.join(unknown)}" if unknown else
                  ", ".join(sandbox.loopback))
            print(f"note  [sandbox] loopback: {', '.join(sandbox.loopback)} can reach every service on this machine's "
                  "loopback, this factory's own server included")
            status = sandbox.browser_status()
            print(f"warn  {status.message}" if status.warning else f"note  {status.message}")
            if status.python:
                print(f"note  `browser run` uses Python {status.python}")
        if sandbox.python_setting:
            python = sandbox.run_python()
            check("[sandbox] python", bool(python.executable), str(python.executable or python.problem))
    else:
        print("note  [sandbox] is off: agents run with your full privileges")
    return 0 if ok else 1


def cmd_token(args: argparse.Namespace) -> int:
    """Save the sandboxed agents' login token (from `claude setup-token`) where only the orchestrator reads it."""
    if args.token:
        print("factory: don't pass the token as an argument: it lands in your shell history and `ps`.\n"
              "  Run `factory token` with no arguments and paste it at the hidden prompt,\n"
              "  or pipe it in: pbpaste | factory token\n"
              "  Then remove the line you just typed from your shell history (zsh: ~/.zsh_history).",
              file=sys.stderr)
        return 2
    config = load(find_repo(Path(args.repo) if args.repo else None))
    path = Sandbox(config).token_file
    token = (sys.stdin.read() if not sys.stdin.isatty()
             else getpass.getpass("Paste the token from `claude setup-token` (input hidden): ")).strip()
    if not token or any(c.isspace() for c in token):
        print("factory: that doesn't look like a token", file=sys.stderr)
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    path.chmod(0o600)
    print(f"saved to {path} (readable only by you; sandboxed agents can't read it)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="factory", description="Issue-driven software factory on headless Claude Code.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="set up the factory in the current git repository")
    p.add_argument("--force", action="store_true", help="overwrite existing factory files")
    p.add_argument("--agents", action="store_true", help="copy the agent prompts to factory/agents/ to customise")
    p.add_argument("--no-labels", action="store_true", help="don't create the GitHub labels")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("serve", help="start this machine's factory server and web UI",
                       description="Starts the one server for this machine. It serves every repository on the "
                                   "machine's list (see `factory repos`). Run inside a repository that has a "
                                   "factory/ folder, it adds that repository to the list first. If the server is "
                                   "already running it says so and exits. With --tailnet it also shares the UI on "
                                   "this machine's Tailscale tailnet while it runs. It runs detached, logging to "
                                   "server.log, until `factory stop`, and on a Mac it also starts the menu bar icon "
                                   "(whose Quit Factory stops both). With --foreground it runs in the terminal "
                                   "until Ctrl-C.")
    p.add_argument("--repo", help="a repository to put on the list before starting")
    p.add_argument("--host", help="default: [server] host in ~/.software-factory/config.toml, or 127.0.0.1")
    p.add_argument("--port", type=int, help="default: [server] port in ~/.software-factory/config.toml, or 8765")
    p.add_argument("--open", action="store_true", help="open the UI in a browser")
    p.add_argument("--tailnet", action="store_true",
                   help="also share the UI on this machine's Tailscale tailnet with `tailscale serve` (never funnel)")
    p.add_argument("--watch", nargs="?", const="", metavar="SECONDS",
                   help="start every repository with Auto-refresh on, overriding its saved state and [watch] "
                        "interval (bare: its own interval, or 60); 0 starts it off. Not saved")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--foreground", action="store_true",
                      help="run the server in this terminal until Ctrl-C instead of in the background")
    mode.add_argument("--background", action="store_true",
                      help="the default: start the server as a detached process writing to "
                           "~/.software-factory/server.log (the previous one kept as server.log.1) and return once "
                           "it answers; stop it with `factory stop`")
    p.add_argument("--no-menubar", action="store_true", help="don't start the macOS menu bar icon")
    p.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)  # the locked descriptor --background passes on
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("stop", help="stop this machine's factory server",
                       description="Asks the server holding this machine's lock to shut down, as Ctrl-C does, and "
                                   "waits until it has, then quits the menu bar icon. When jobs are running it asks "
                                   "first.")
    p.add_argument("--yes", "-y", action="store_true", help="don't ask when jobs are running")
    p.add_argument("--keep-menubar", action="store_true", help=argparse.SUPPRESS)  # the icon's own stops
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("menubar", help="show the factory's state in the macOS menu bar",
                       description="Puts an icon in the macOS menu bar that shows whether this machine's factory "
                                   "server is up, how many jobs are running, and whether a job needs you or "
                                   "something is broken. It runs detached until you "
                                   "choose Quit Factory in its menu, which stops the server too. Needs the menubar "
                                   "extra.")
    p.set_defaults(func=cmd_menubar)

    p = sub.add_parser("add", help="put a repository on the list this machine's server serves")
    p.add_argument("path", nargs="?", help="a path inside the repository (default: the current one)")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("remove", help="take a repository off the list (nothing in it is touched)")
    p.add_argument("name", help="its name from `factory repos`, or its path")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("repos", help="list the repositories this machine's server serves")
    p.set_defaults(func=cmd_repos)

    p = sub.add_parser("status", help="print jobs, stages and cost")
    p.add_argument("--repo")
    p.add_argument("--denials", action="store_true",
                   help="print every job's refused tool calls, grouped by pattern, with suggested config lines")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("replay", help="re-run a past job's issue from its starting commit and compare the two runs",
                       description="Re-runs a past job's issue.md through intake → approve, starting from the "
                                   "commit the job started from (its base_sha), with the current prompts and config. "
                                   "It writes nothing to GitHub and pushes nothing: would-be GitHub writes go to "
                                   "factory/replays/<job-id>-<n>/skipped.jsonl. Prints, and saves as report.md, "
                                   "a table comparing the replay with the original.")
    p.add_argument("job_id", help="the job to replay, e.g. 004-add-a-feature")
    p.add_argument("--repo", help="repository path (default: the current one)")
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("queue-pr", help="put a pull request made outside the factory in its merge queue",
                       description="Asks this machine's running factory server to merge an open pull request made "
                                   "outside the factory, in its turn with the factory's own. On its turn the factory "
                                   "brings the branch up to date with the base, waits for its checks and merges it. "
                                   "No agent fixes it: a conflict or a failing check takes it out of the queue for "
                                   "you, and the queue goes on. Only a program run on this computer by its user can "
                                   "do this.")
    p.add_argument("number", type=int, help="the pull request's number")
    p.add_argument("--wait", action="store_true",
                   help="wait until it is merged (exit 0) or needs you (exit 1)")
    p.add_argument("--remove", action="store_true", help="take it out of the merge queue instead")
    p.add_argument("--repo", help="the repository (default: the one you are in)")
    p.set_defaults(func=cmd_queue_pr)

    p = sub.add_parser("doctor", help="check the prerequisites")
    p.add_argument("--repo")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("vscode", help="install or update the VS Code extension from this factory's copy",
                       description="Builds the VS Code extension's .vsix from the files this factory ships and "
                                   "installs it with `code --install-extension --force`. Needs no Node or network.")
    p.add_argument("--code", metavar="PATH",
                   help="the `code` program to install with (default: PATH, then VS Code's usual places)")
    p.set_defaults(func=cmd_vscode)

    p = sub.add_parser("token",help="save the sandboxed agents' Claude login token (from `claude setup-token`)",
                       description="Reads the token from a hidden prompt, or from stdin (e.g. `pbpaste | factory token`).")
    p.add_argument("--repo")
    p.add_argument("token", nargs="?", help=argparse.SUPPRESS)  # only to explain why it isn't accepted
    p.set_defaults(func=cmd_token)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"factory: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
