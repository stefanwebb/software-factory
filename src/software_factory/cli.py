"""`factory` command line: init, serve, status, replay, doctor, token."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import webbrowser
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__, costs, denials, roles
from .config import (MIN_WATCH_INTERVAL, Config, ConfigError, Paths, check_claude_extra_args, check_escalate_paths,
                     check_forbidden_paths, check_watch_interval, find_repo, load)
from .roles import ROLES
from .sandbox import Sandbox

if TYPE_CHECKING:
    from .store import Store

GITIGNORE = ("/factory/jobs/", "/factory/replays/", "/.worktrees/")
LABELS = {
    "queue": ("5319E7", "Build this with the software factory"),
    "needs_info": ("FBCA04", "The software factory asked the author a question"),
    "needs_human": ("D93F0B", "The software factory needs a human decision"),
    "approved": ("0E8A16", "The software factory approved this; a human merges it"),
}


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
    """A first guess at the repo's checks; `factory init` writes them commented if unsure."""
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


def checks_script(cmds: list[str]) -> str:
    template = resources.files("software_factory").joinpath("templates/checks.sh").read_text()
    if cmds:
        body = "\n".join(cmds)
    else:
        body = ('echo "factory/checks.sh has no checks yet: add this repo\'s test, lint, typecheck and build '
                'commands." >&2\nexit 1')
    return template.replace("{{CHECKS}}", body)


def cmd_init(args: argparse.Namespace) -> int:
    repo = find_repo()
    paths = Paths(repo)
    paths.factory.mkdir(exist_ok=True)
    wrote = []

    if paths.config.exists() and not args.force:
        print(f"keep   {paths.config.relative_to(repo)} (exists; --force to overwrite)")
    else:
        text = resources.files("software_factory").joinpath("templates/config.toml").read_text()
        base = detect_base(repo)
        text = re.sub(r'^base_branch = ".*"$', f'base_branch = "{base}"', text, count=1, flags=re.M)
        paths.config.write_text(text)
        wrote.append(paths.config)

    if paths.checks.exists() and not args.force:
        print(f"keep   {paths.checks.relative_to(repo)} (exists; --force to overwrite)")
    else:
        paths.checks.write_text(checks_script(detect_checks(repo)))
        paths.checks.chmod(0o755)
        wrote.append(paths.checks)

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
          "  1. Check factory/checks.sh runs this repo's real checks and passes: bash factory/checks.sh\n"
          "  2. Review factory/config.toml (models, concurrency, builder_bash permissions).\n"
          "  3. Commit factory/ and .gitignore, and push them to the base branch.\n"
          "  4. Agents run sandboxed ([sandbox] in config.toml). Install the runtime with\n"
          "     `npm install -g @anthropic-ai/sandbox-runtime`, run `claude setup-token`, and save\n"
          "     the token with `factory token`. Then check everything with: factory doctor\n"
          "  5. Label an issue `factory`, then run: factory serve")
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


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .factory import Factory
    from .server import create_app

    config = load(find_repo(Path(args.repo) if args.repo else None))
    interval = resolve_watch(args.watch, config)
    if problems := Sandbox(config).problems():
        print("factory: agents run sandboxed, but:\n" + "\n".join(f"  - {p}" for p in problems), file=sys.stderr)
        return 1
    host = args.host or config["server"]["host"]
    port = args.port or config["server"]["port"]
    app = create_app(Factory(config, watch=interval))
    app.state.allow_remote = host not in ("127.0.0.1", "localhost", "::1")
    url = f"http://{'localhost' if not app.state.allow_remote else host}:{port}/"
    print(f"Software factory for {config.paths.repo}\n  {url}")
    if interval:
        print(f"  watching the queue every {interval}s")
    if args.open:
        webbrowser.open(url)
    uvicorn.run(app, host=host, port=port, log_level="info")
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
    claude = _out([config["claude"]["binary"], "--version"], repo)
    check("claude CLI", claude is not None, claude or "not found")
    check("gh authenticated", _out(["gh", "auth", "status"], repo) is not None)
    remote = _out(["git", "remote", "get-url", "origin"], repo)
    check("git origin", remote is not None, remote or "no origin remote")
    check(f"origin/{config.base} exists",
          _out(["git", "ls-remote", "--exit-code", "--heads", "origin", config.base], repo) is not None)
    check("factory/checks.sh", config.paths.checks.exists())
    ignored = _out(["git", "check-ignore", "factory/jobs/x", "factory/replays/x", ".worktrees/x"], repo)
    check("runtime state gitignored", bool(ignored) and len(ignored.splitlines()) == 3)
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
    else:
        print("note  [sandbox] is off: agents and checks run with your full privileges")
    if args.checks and config.paths.checks.exists():
        res = subprocess.run(["bash", str(config.paths.checks)], cwd=repo)
        check("checks.sh passes in the main checkout", res.returncode == 0)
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

    p = sub.add_parser("serve", help="start the orchestrator web UI")
    p.add_argument("--repo", help="repository path (default: the current one)")
    p.add_argument("--host")
    p.add_argument("--port", type=int)
    p.add_argument("--open", action="store_true", help="open the UI in a browser")
    p.add_argument("--watch", nargs="?", const="", metavar="SECONDS",
                   help="check the queue on a timer (default: [watch] interval, or 60); 0 turns it off")
    p.set_defaults(func=cmd_serve)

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

    p = sub.add_parser("doctor", help="check the prerequisites")
    p.add_argument("--repo")
    p.add_argument("--checks", action="store_true", help="also run factory/checks.sh")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("token", help="save the sandboxed agents' Claude login token (from `claude setup-token`)",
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
