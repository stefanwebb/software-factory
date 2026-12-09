"""`factory` command line: init, serve, status, doctor."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import webbrowser
from importlib import resources
from pathlib import Path

from . import __version__, costs
from .config import ConfigError, Paths, find_repo, load
from .roles import ROLES

GITIGNORE = ("/factory/jobs/", "/.worktrees/")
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
          "  4. Label an issue `factory`, then run: factory serve")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .factory import Factory
    from .server import create_app

    config = load(find_repo(Path(args.repo) if args.repo else None))
    host = args.host or config["server"]["host"]
    port = args.port or config["server"]["port"]
    app = create_app(Factory(config))
    app.state.allow_remote = host not in ("127.0.0.1", "localhost", "::1")
    url = f"http://{'localhost' if not app.state.allow_remote else host}:{port}/"
    print(f"Software factory for {config.paths.repo}\n  {url}")
    if args.open:
        webbrowser.open(url)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    from .store import Store

    config = load(find_repo(Path(args.repo) if args.repo else None))
    store = Store(config)
    store.load_all()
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
    claude = _out([config["claude"]["binary"], "--version"], repo)
    check("claude CLI", claude is not None, claude or "not found")
    check("gh authenticated", _out(["gh", "auth", "status"], repo) is not None)
    remote = _out(["git", "remote", "get-url", "origin"], repo)
    check("git origin", remote is not None, remote or "no origin remote")
    check(f"origin/{config.base} exists",
          _out(["git", "ls-remote", "--exit-code", "--heads", "origin", config.base], repo) is not None)
    check("factory/checks.sh", config.paths.checks.exists())
    ignored = _out(["git", "check-ignore", "factory/jobs/x", ".worktrees/x"], repo)
    check("runtime state gitignored", bool(ignored) and len(ignored.splitlines()) == 2)
    if args.checks and config.paths.checks.exists():
        res = subprocess.run(["bash", str(config.paths.checks)], cwd=repo)
        check("checks.sh passes in the main checkout", res.returncode == 0)
    return 0 if ok else 1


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
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("status", help="print jobs, stages and cost")
    p.add_argument("--repo")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("doctor", help="check the prerequisites")
    p.add_argument("--repo")
    p.add_argument("--checks", action="store_true", help="also run factory/checks.sh")
    p.set_defaults(func=cmd_doctor)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as e:
        print(f"factory: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
