from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import FAKE_BIN, TOKEN, settle, sh
from software_factory import cli
from software_factory.sandbox import BROWSER_FLAGS, Launch, Sandbox, find_browser

# The browser script as it was before a role could have the browser without `browser run`: with a Python, it mustn't
# change.
BROWSER_SCRIPT_BEFORE = """#!/bin/sh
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


def stand_in(path: Path, body: str) -> Path:
    """A small executable at `path` that runs `body` with /bin/sh."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)
    return path


def srt_calls(sandbox) -> list[dict]:
    path = sandbox.claude_dir / "srt.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def test_agents_run_in_their_own_profiles(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    sandbox.scenario(builder=[{"_action": "bad"}])  # the PR's checks fail, so the merger runs too
    f = sandbox.factory(auto_merge=True)
    f.sandbox.loopback, f.sandbox.unix_sockets = ["builder", "reviewer-code"], ["/tmp/tool.sock"]
    chrome = sandbox.repo.parent / "browsers" / "chrome"  # any program will do: nothing starts it here
    chrome.parent.mkdir()
    chrome.write_text("#!/bin/sh\n")
    chrome.chmod(0o755)
    f.sandbox.browser_setting = str(chrome)
    job = await f.run_issue(1)
    await settle(f)
    job = f.store.get(job["id"])
    assert job["stage"] == "merged", job.get("error")

    launches = srt_calls(sandbox)
    by_name = {Path(c["settings_path"]).stem: c for c in launches}
    runs = {r["id"]: r for r in job["runs"]}
    # Waiting for the PR's checks runs nothing on this machine: only agents go through srt.
    assert set(by_name) == {r["id"] for r in runs.values() if r["kind"] == "agent"}
    assert {r["agent"] for r in runs.values()} == {"intake", "spec-writer", "builder", "reviewer-code", "approver",
                                                   "ci", "merger"}

    home = str(Path.home().resolve())
    worktree = str(Path(job["worktree"]).resolve())
    job_dir = f.job_dir(job).resolve()
    for name, call in by_name.items():
        fs, net = call["settings"]["filesystem"], call["settings"]["network"]["allowedDomains"]
        assert home in fs["denyRead"]
        assert not any("github" in d for d in net)
        assert "GH_TOKEN" not in call["env"] and "FAKE_GH_STATE" not in call["env"]
        agent = runs[name]["agent"]
        writer = agent in ("builder", "merger")
        assert "api.anthropic.com" in net
        assert str(job_dir / "claude") in fs["allowWrite"]
        assert (worktree in fs["allowWrite"]) == writer, name
        assert not any(".git" in p for p in fs["allowWrite"]) or writer
        assert not any(p.endswith("/.git/hooks") or p.endswith("/.git/config") for p in fs["allowWrite"])
        # Local ports only for the roles [sandbox] loopback lists; the listed sockets for everyone.
        assert call["settings"]["network"]["allowLocalBinding"] is (agent in ("builder", "reviewer-code")), name
        assert call["settings"]["network"]["allowUnixSockets"] == [str(Path("/tmp/tool.sock").resolve())]

    for call in sandbox.calls():
        assert call["has_token"]
        assert call["env"]["CLAUDE_CONFIG_DIR"] == str(job_dir / "claude")
        assert call["env"]["TMPDIR"] == call["env"]["CLAUDE_CODE_TMPDIR"] == str(job_dir / "tmp")
        assert call["env"]["FAKE_GH_STATE"] is None
        assert call["env"]["GIT_CONFIG_GLOBAL"].startswith(str(job_dir / "sandbox"))
        assert "Sandbox: you run in an OS sandbox" in call["prompt"]
        assert ("You may use local ports" in call["prompt"]) == (call["role"] in ("builder", "reviewer-code"))
        assert ("You can't bind or connect to local ports" in call["prompt"]) == (call["role"] not in ("builder", "reviewer-code"))
        # ... and with the ports comes the headless browser: its script, a pre-approved rule and its folder to read.
        script = job_dir / "sandbox" / "browser"
        has_browser = call["role"] in ("builder", "reviewer-code")
        assert (f"Headless browser: `{script} --timeout=8000 --window-size=1280,900 --screenshot=$TMPDIR/page.png <url>`"
                in call["prompt"]) == has_browser
        assert (f"Bash({script} *)" in call["allowed"]) == has_browser
        assert (f"{script} run goto" in call["prompt"]) == has_browser
        assert ("`--window-size=390,844`, also accepted by `run`" in call["prompt"]) == has_browser
    text = (job_dir / "sandbox" / "browser").read_text()
    assert text.startswith("#!/bin/sh\n") and f"\n{chrome.resolve()} --headless --no-sandbox --single-process" in text
    assert '--user-data-dir="$TMPDIR/browser-profile" "$@" &\n' in text and "sleep 60; kill" in text
    assert os.access(job_dir / "sandbox" / "browser", os.X_OK)
    # `browser run` starts the driver copied next to the script, with the factory's own Python.
    driver = (job_dir / "sandbox" / "browser_driver.py").read_text()
    assert "\nFLAGS: tuple[str, ...] = ('--headless', '--no-sandbox', '--single-process'" in driver
    assert f'-I {job_dir / "sandbox" / "browser_driver.py"} {chrome.resolve()} "$@" &\n' in text
    assert text == BROWSER_SCRIPT_BEFORE.format(
        browser=chrome.resolve(), flags=" ".join(BROWSER_FLAGS), seconds=60, python=Path(sys.executable).resolve(),
        driver=job_dir / "sandbox" / "browser_driver.py")  # what the script was before `browser run` could be missing
    python = str(Path(sys.executable).resolve().parent)
    for name, call in by_name.items():
        browser_role = runs[name]["agent"] in ("builder", "reviewer-code")
        reads = call["settings"]["filesystem"]["allowRead"]
        assert (str(chrome.parent.resolve()) in reads) == browser_role, name
        assert (python in reads) == browser_role, name


def test_keeps_the_plain_browser_when_its_python_would_open_the_home_folder(sandbox, tmp_path, monkeypatch, capsys):
    from software_factory.sandbox import python_reads
    home = tmp_path / "home"
    uv = home / ".local" / "share" / "uv" / "python" / "cpython-3.12"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "executable", str(uv / "bin" / "python3.12"))
    monkeypatch.setattr(sys, "base_prefix", str(uv))
    assert python_reads() == ([(uv / "bin").resolve(), uv.resolve()], "")
    f = sandbox.factory()
    f.sandbox.loopback, f.sandbox.browser_setting = ["builder"], str(FAKE_BIN / "gh")  # any program will do
    assert f.sandbox.browser("builder") == (FAKE_BIN / "gh").resolve()
    cfg = sandbox.repo / "factory" / "config.toml"
    plain = cfg.read_text()
    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")  # keep the sandbox self-test out of this
    code = cli.main(["doctor", "--repo", str(sandbox.repo)])  # the exit code without loopback roles
    capsys.readouterr()
    cfg.write_text(plain.replace("[sandbox]\n", f'[sandbox]\nloopback = ["builder"]\n'
                                                f'browser = "{FAKE_BIN / "gh"}"\n'))
    assert cli.main(["doctor", "--repo", str(sandbox.repo)]) == code
    out = capsys.readouterr().out
    assert f"note  headless browser for those roles: {(FAKE_BIN / 'gh').resolve()}" in out
    assert f"note  `browser run` uses Python {(uv / 'bin' / 'python3.12').resolve()}" in out

    # A Python installed into the home folder, a folder directly in it, or above it: the roles keep the browser, but
    # without `browser run`.
    for executable, prefix in ((uv / "bin" / "python3", home / ".local"), (home / "python3", uv),
                               (uv / "bin" / "python3", home), (uv / "bin" / "python3", tmp_path)):
        monkeypatch.setattr(sys, "executable", str(executable))
        monkeypatch.setattr(sys, "base_prefix", str(prefix))
        folders, reason = python_reads()
        assert folders == [] and "would open too much of your home folder" in reason, (executable, prefix)
        assert f.sandbox.browser("builder") == (FAKE_BIN / "gh").resolve()
    launch = f.sandbox.agent(tmp_path / "job", "01-builder", role="builder", cwd=sandbox.repo, claude="claude",
                             git_dirs=(sandbox.repo / ".git", sandbox.repo / ".git"))
    assert str(tmp_path.resolve()) not in launch.profile["filesystem"]["allowRead"]
    text = (tmp_path / "job" / "sandbox" / "browser").read_text()
    assert "browser_driver.py" not in text.split("\n", 4)[-1] and " -I " not in text  # past the comment lines
    assert "printf '%s\\n' 'browser run: not available: the factory'" in text and "\nexit 2\n" in text
    assert not (tmp_path / "job" / "sandbox" / "browser_driver.py").exists()
    assert cli.main(["doctor", "--repo", str(sandbox.repo)]) == code  # a warning, not a failed check
    out = capsys.readouterr().out
    assert ("warn  The [sandbox] loopback roles (builder) have a headless browser for screenshots and DOM dumps, but "
            "no `browser run` to interact with pages: the factory's Python is in ") in out
    assert "Set [sandbox] python to a Python that isn't in your home folder" in out
    assert "`browser run` uses Python" not in out
    assert "note  headless browser" not in out

    # No browser at all: missing, with its own fix.
    cfg.write_text(plain.replace("[sandbox]\n", f'[sandbox]\nloopback = ["builder"]\n'
                                                f'browser = "{tmp_path / "missing"}"\n'))
    assert cli.main(["doctor", "--repo", str(sandbox.repo)]) == code
    out = capsys.readouterr().out
    assert ("warn  The [sandbox] loopback roles (builder) have no headless browser: none was found on this machine. "
            "Set [sandbox] browser to a Chromium-family binary, or run `npx playwright install chromium`.") in out


def test_browser_status_says_why_the_loopback_roles_have_none(sandbox, tmp_path, monkeypatch):
    from software_factory import sandbox as sandbox_mod
    monkeypatch.setattr(sandbox_mod, "PLAYWRIGHT_CACHES", (str(tmp_path / "cache"),))  # an empty Playwright cache
    base = sandbox.factory().config.data["sandbox"]
    roles = ["builder", "reviewer-ux"]

    def box(**settings) -> Sandbox:
        return sandbox.factory(sandbox={**base, "loopback": roles, **settings}).sandbox

    # A usable browser: available, and the loopback roles get it.
    chrome = box(browser=str(FAKE_BIN / "gh"))  # any program will do
    status = chrome.browser_status()
    assert status.state == "available" and not status.warning and status.binary == (FAKE_BIN / "gh").resolve()
    assert status.message == f"headless browser for those roles: {status.binary}" and status.prompt_line == ""
    assert all(chrome.browser(role) == status.binary for role in roles) and chrome.browser("reviewer-code") is None
    assert status.to_dict()["binary"] == str(status.binary)
    assert status.python == Path(sys.executable).resolve() and status.to_dict()["python"] == str(status.python)

    # No browser at all: missing, with both fixes.
    status = box(browser=str(tmp_path / "missing")).browser_status()
    assert (status.state, status.roles, status.binary) == ("missing", roles, None)
    assert status.reason == "none was found on this machine"
    assert status.message == ("The [sandbox] loopback roles (builder, reviewer-ux) have no headless browser: none was "
                              "found on this machine. Set [sandbox] browser to a Chromium-family binary, or run "
                              "`npx playwright install chromium`.")
    assert box().browser_status().state == "missing"  # nothing set, and nothing in Playwright's cache
    assert box().browser("builder") is None

    # A browser, but the factory's Python is in a folder directly in the home folder: limited, without `browser run`.
    home = tmp_path / "home"
    python = home / ".local" / "bin" / "python3"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr(sys, "base_prefix", str(home / ".local"))
    limited = box(browser=str(FAKE_BIN / "gh"))
    status = limited.browser_status()
    assert (status.state, status.binary, status.python) == ("limited", (FAKE_BIN / "gh").resolve(), None)
    assert status.warning
    assert status.reason == sandbox_mod.python_reads()[1] and "would open too much of your home folder" in status.reason
    assert status.message == ("The [sandbox] loopback roles (builder, reviewer-ux) have a headless browser for "
                              "screenshots and DOM dumps, but no `browser run` to interact with pages: "
                              f"{status.reason}. {sandbox_mod.LIMITED_REMEDY}")
    assert status.prompt_line == ""
    assert all(limited.browser(role) == status.binary for role in roles)
    assert box(browser=str(tmp_path / "missing")).browser_status().state == "missing"  # missing wins over limited
    assert status.to_dict() == {"state": "limited", "roles": roles, "binary": str(status.binary),
                                "reason": status.reason, "remedy": status.remedy, "message": status.message,
                                "python": None}

    # Nothing to say: the sandbox off, or no role in loopback.
    assert box(enabled=False).browser_status() is None
    assert box(loopback=[]).browser_status() is None


async def test_loopback_roles_without_a_browser_are_told_why_once(sandbox, tmp_path, monkeypatch):
    from software_factory import sandbox as sandbox_mod
    monkeypatch.setattr(sandbox_mod, "PLAYWRIGHT_CACHES", (str(tmp_path / "cache"),))
    sandbox.add_issue(1, "Add a settings page")
    sandbox.scenario(intake=[{"risk": "medium", "surfaces": ["ui"]}])  # the UX and UI reviewers run too
    listed = ("builder", "reviewer-ux", "reviewer-ui")
    f = sandbox.factory()
    f.sandbox.loopback, f.sandbox.browser_setting = list(listed), str(tmp_path / "missing")
    job = await f.run_issue(1)
    await settle(f)
    job = f.store.get(job["id"])
    assert job["stage"] == "approved", job.get("error")

    script = f.sandbox.browser_command(f.job_dir(job))
    calls = sandbox.calls()
    assert set(listed) <= {c["role"] for c in calls}
    for call in calls:
        told = "Headless browser: none, because none was found on this machine." in call["prompt"]
        assert told == (call["role"] in listed), call["role"]
        assert "run goto" not in call["prompt"] and "--screenshot" not in call["prompt"]
        assert not any(str(script) in rule for rule in call["allowed"])
        assert "Headless browser: `" not in call["prompt"]
    assert not script.exists()
    lines = [a["text"] for a in job["activity"] if "ran without a headless browser" in a["text"]]
    assert lines == ["builder ran without a headless browser: none was found on this machine"]
    assert job["browser_warned"] is True


def _home_python(monkeypatch, home: Path) -> Path:
    """Put the factory's own Python into ~/python, which the sandbox mustn't open (~/.local/bin is in [sandbox] read)."""
    (home / "python" / "bin").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "executable", str(home / "python" / "bin" / "python3"))
    monkeypatch.setattr(sys, "base_prefix", str(home / "python"))
    return home / "python"


def _builder(box: Sandbox, sandbox, job: Path) -> Launch:
    return box.agent(job, "01-builder", role="builder", cwd=sandbox.repo, claude="claude",
                     git_dirs=(sandbox.repo / ".git", sandbox.repo / ".git"))


def _fake_python(path: Path, prefix: Path, version: str = "3.12", before: str = "") -> Path:
    """A stand-in Python that answers the sandbox's query with `prefix` and `version`."""
    return stand_in(path, f"{before}printf '%s\\n%s\\n' '{prefix}' '{version}'")


def test_browser_run_unavailable_without_a_qualifying_python(sandbox, tmp_path, monkeypatch):
    home = tmp_path / "home"
    _home_python(monkeypatch, home)
    chrome = stand_in(tmp_path / "opt" / "chrome" / "chrome", 'echo "$@"')
    base = sandbox.factory().config.data["sandbox"]
    box = sandbox.factory(sandbox={**base, "loopback": ["builder"], "browser": str(chrome)}).sandbox
    status = box.browser_status()
    assert (status.state, status.binary) == ("limited", chrome.resolve())

    job = tmp_path / "job"
    launch = _builder(box, sandbox, job)
    script = Sandbox.browser_command(job)
    text = script.read_text()
    assert sys.executable not in text and str(job / "sandbox" / "browser_driver.py") not in text and " -I " not in text
    assert not (script.parent / "browser_driver.py").exists()
    env = {**os.environ, "TMPDIR": str(tmp_path)}
    plain = subprocess.run([str(script), "--dump-dom", "http://x"], capture_output=True, text=True, env=env)
    assert plain.returncode == 0
    assert plain.stdout == (f"{' '.join(BROWSER_FLAGS)} --user-data-dir={tmp_path}/browser-profile --dump-dom "
                            "http://x\n")
    run = subprocess.run([str(script), "run", "goto", "http://x"], capture_output=True, text=True, env=env)
    assert run.returncode == 2 and run.stdout == ""
    assert len(run.stderr.splitlines()) == 1
    assert run.stderr.startswith("browser run: not available: the factory's Python is in "), run.stderr
    reads = launch.profile["filesystem"]["allowRead"]
    assert str(chrome.parent.resolve()) in reads
    assert not any(p.startswith(str(home.resolve())) for p in reads), reads


async def test_limited_browser_prompt_has_no_run(sandbox, tmp_path, monkeypatch):
    from software_factory import sandbox as sandbox_mod
    reason = "the factory's Python is in /nowhere/.local, and letting the sandbox read that folder would open too much"
    monkeypatch.setattr(sandbox_mod, "python_reads", lambda: ([], reason))
    sandbox.add_issue(1, "Add a settings page")
    f = sandbox.factory()
    f.sandbox.loopback, f.sandbox.browser_setting = ["builder"], str(FAKE_BIN / "gh")  # any program will do
    job = await f.run_issue(1)
    await settle(f)
    job = f.store.get(job["id"])
    assert job["stage"] == "approved", job.get("error")

    script = f.sandbox.browser_command(f.job_dir(job))
    builders = [c for c in sandbox.calls() if c["role"] == "builder"]
    assert builders
    for call in builders:
        assert (f"Headless browser: `{script} --timeout=8000 --window-size=1280,900 --screenshot=$TMPDIR/page.png "
                "<url>`") in call["prompt"]
        assert f"`{script} --virtual-time-budget=3000 --dump-dom <url>`" in call["prompt"]
        assert f"`{script} run` (clicking and typing in a page) isn't available, because {reason}." in call["prompt"]
        assert "run goto" not in call["prompt"] and "Headless browser: none" not in call["prompt"]
        assert f"Bash({script} *)" in call["allowed"]
    assert script.exists() and not (script.parent / "browser_driver.py").exists()
    assert not [a for a in job["activity"] if "ran without a headless browser" in a["text"]]


def test_sandbox_python_setting_wins_and_is_read(sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    chrome = stand_in(tmp_path / "opt" / "chrome" / "chrome", 'echo "$@"')
    py = _fake_python(tmp_path / "opt" / "py" / "bin" / "python3", tmp_path / "opt" / "py")
    base = sandbox.factory().config.data["sandbox"]
    own = [str(Path(sys.executable).resolve().parent), str(Path(sys.base_prefix).resolve())]

    def check(setting: str, job: Path) -> None:
        box = sandbox.factory(sandbox={**base, "loopback": ["builder"], "browser": str(chrome),
                                       "python": setting}).sandbox
        status = box.browser_status()
        assert (status.state, status.python) == ("available", py.resolve()) and not status.warning
        assert not any("[sandbox] python" in p for p in box.problems())
        reads = _builder(box, sandbox, job).profile["filesystem"]["allowRead"]
        assert str((tmp_path / "opt" / "py" / "bin").resolve()) in reads
        assert str((tmp_path / "opt" / "py").resolve()) in reads
        assert not any(p in reads for p in own), reads
        text = Sandbox.browser_command(job).read_text()
        assert f'\nshift\n{py.resolve()} -I {job.resolve() / "sandbox" / "browser_driver.py"} {chrome.resolve()} "$@" &\n' in text
        assert (job / "sandbox" / "browser_driver.py").exists()

    check(str(py), tmp_path / "job-allowed")  # the factory's own Python would be allowed too
    monkeypatch.setenv("PATH", f"{py.parent}{os.pathsep}{os.environ['PATH']}")
    check("python3", tmp_path / "job-by-name")  # a bare name, found on PATH
    refused = _home_python(monkeypatch, tmp_path / "home")
    own = [str((refused / "bin").resolve()), str(refused.resolve())]
    check(str(py), tmp_path / "job-refused")  # ... or refused


def test_sandbox_python_setting_that_doesnt_qualify_is_a_config_error(sandbox, tmp_path, monkeypatch, capsys):
    from software_factory import sandbox as sandbox_mod
    from software_factory.config import ConfigError
    from software_factory.hub import usable
    from software_factory.machine import Repo
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sandbox_mod, "PYTHON_QUERY_SECONDS", 1)
    chrome = stand_in(tmp_path / "opt" / "chrome" / "chrome", 'echo "$@"')
    opt = tmp_path / "opt"
    cases = [
        (_fake_python(home / "py" / "python3", home / "py"),
         f"it is in {(home / 'py').resolve()}, and letting the sandbox read that folder would open too much of your "
         "home folder"),
        (_fake_python(opt / "old" / "bin" / "python3", opt / "old", "3.7"),
         "it is Python 3.7, and browser run needs 3.8 or later"),
        (_fake_python(opt / "relative" / "bin" / "python3", Path("relative/prefix")),
         "asking it for its version failed: it reported a base prefix that isn't an absolute path: 'relative/prefix'"),
        (opt / "nowhere" / "python3", "it wasn't found (not a file, and not a name on PATH)"),
        (stand_in(opt / "broken" / "bin" / "python3", "echo first >&2; echo it broke >&2; exit 1"),
         "asking it for its version failed: it broke"),
        (stand_in(opt / "slow" / "bin" / "python3", "exec sleep 5"),
         "asking it for its version didn't answer within 1 seconds"),
    ]
    base = sandbox.factory().config.data["sandbox"]
    cfg = sandbox.repo / "factory" / "config.toml"
    plain = cfg.read_text()
    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")  # keep the sandbox self-test out of this
    for python, reason in cases:
        expected = f"[sandbox] python = '{python}' can't be used for `browser run`: {reason}"
        box = sandbox.factory(sandbox={**base, "loopback": ["builder"], "browser": str(chrome),
                                       "python": str(python)}).sandbox
        assert expected in box.problems(), box.problems()
        with pytest.raises(sandbox_mod.SandboxError, match=r"\[sandbox\] python"):
            box.check()  # the same list stops an agent run
        # the factory's own Python is allowed, but it isn't used in its place
        status = box.browser_status()
        assert (status.state, status.reason, status.python) == ("limited", reason, None)
        assert sandbox.factory(sandbox={**base, "python": str(python)}).sandbox.problems()[-1] == expected  # no roles
        cfg.write_text(plain.replace("[sandbox]\n", f'[sandbox]\nloopback = ["builder"]\nbrowser = "{chrome}"\n'
                                                    f'python = "{python}"\n'))
        with pytest.raises(ConfigError, match=r"\[sandbox\] python"):
            usable(Repo("repo", sandbox.repo))
        assert cli.main(["doctor", "--repo", str(sandbox.repo)]) == 1
        assert f"FAIL  [sandbox] python: {reason}\n" in capsys.readouterr().out

    # A good one is an ok check, and doctor names it.
    py = _fake_python(opt / "py" / "bin" / "python3", opt / "py")
    cfg.write_text(plain.replace("[sandbox]\n", f'[sandbox]\nloopback = ["builder"]\nbrowser = "{chrome}"\n'
                                                f'python = "{py}"\n'))
    cli.main(["doctor", "--repo", str(sandbox.repo)])
    out = capsys.readouterr().out
    assert f"ok    [sandbox] python: {py.resolve()}\n" in out and f"note  `browser run` uses Python {py.resolve()}\n" in out
    assert not any("[sandbox] python" in p for p in sandbox_mod.Sandbox(sandbox.factory().config).problems())

    for bad in (3, ["python3"], True):
        with pytest.raises(ConfigError, match=r"\[sandbox\] python"):
            sandbox.factory(sandbox={**base, "python": bad})


def test_sandbox_python_is_queried_once(sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    counter = tmp_path / "queries"
    chrome = stand_in(tmp_path / "opt" / "chrome" / "chrome", 'echo "$@"')
    py = _fake_python(tmp_path / "opt" / "py" / "bin" / "python3", tmp_path / "opt" / "py",
                      before=f"echo x >> '{counter}'\n")
    base = sandbox.factory().config.data["sandbox"]
    box = sandbox.factory(sandbox={**base, "loopback": ["builder"], "browser": str(chrome), "python": str(py)}).sandbox
    for n in range(3):
        assert box.browser_status().state == "available" and box.browser("builder") == chrome.resolve()
        assert not any("[sandbox] python" in p for p in box.problems())
        _builder(box, sandbox, tmp_path / f"job-{n}")
    assert counter.read_text() == "x\n"
    other = _fake_python(tmp_path / "opt" / "py2" / "bin" / "python3", tmp_path / "opt" / "py2",
                         before=f"echo y >> '{counter}'\n")
    box.python_setting = str(other)  # a changed setting is asked again
    assert box.browser_status().python == other.resolve()
    assert counter.read_text() == "x\ny\n"


def test_sandbox_python_is_public_and_cached(sandbox, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    counter = tmp_path / "queries"
    py = _fake_python(tmp_path / "opt" / "py" / "bin" / "python3", tmp_path / "opt" / "py",
                      before=f"echo x >> '{counter}'\n")
    base = sandbox.factory().config.data["sandbox"]
    box = sandbox.factory(sandbox={**base, "python": str(py)}).sandbox
    assert box.run_python().executable == py.resolve()
    assert not box.run_python().problem
    assert counter.read_text() == "x\n"
    assert [name for name in dir(box) if name.endswith("run_python")] == ["run_python"]  # no private alias


def test_find_browser_prefers_the_setting_then_playwrights_newest_shell(tmp_path, monkeypatch):
    from software_factory import sandbox as sandbox_mod
    monkeypatch.setattr(sandbox_mod, "PLAYWRIGHT_CACHES", (str(tmp_path / "cache"),))
    assert sandbox_mod.find_browser() is None
    for revision, folder, name in ((1217, "chrome-mac", "headless_shell"), (1248, "chrome-headless-shell-mac-arm64",
                                                                            "chrome-headless-shell")):
        binary = tmp_path / "cache" / f"chromium_headless_shell-{revision}" / folder / name
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\n")
        binary.chmod(0o755)
    (tmp_path / "cache" / "chromium-1300").mkdir()  # the full browser isn't used
    assert sandbox_mod.find_browser() == binary.resolve()
    assert sandbox_mod.find_browser(str(FAKE_BIN / "gh")) == (FAKE_BIN / "gh").resolve()
    assert sandbox_mod.find_browser("sh") == Path(shutil.which("sh")).resolve()
    assert sandbox_mod.find_browser(str(tmp_path / "missing")) is None


def test_sandbox_loopback_and_sockets_must_be_lists_of_strings(sandbox):
    from software_factory.config import ConfigError
    base = sandbox.factory().config.data["sandbox"]
    assert sandbox.factory().sandbox.loopback == [] and not sandbox.factory().sandbox.local_ports("builder")
    assert sandbox.factory(sandbox={**base, "loopback": ["builder"]}).sandbox.local_ports("builder")
    for key in ("loopback", "unix_sockets"):
        for bad in ("builder", [1], True):
            with pytest.raises(ConfigError, match=rf"\[sandbox\] {key}"):
                sandbox.factory(sandbox={**base, key: bad})


async def test_a_commit_holding_the_token_is_never_pushed(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    sandbox.scenario(builder=[{"_action": "leak"}])
    f = sandbox.factory()
    job = await f.run_issue(1)
    await settle(f)
    job = f.store.get(job["id"])
    assert job["stage"] == "build" and "contains the agents' Claude login token" in job["error"]
    assert TOKEN not in job["error"]
    assert sh(sandbox.origin, "git", "branch", "--list", job["branch"]).strip() == ""
    assert not sandbox.gh()["prs"]


@pytest.mark.parametrize("missing", ["srt", "token"])
async def test_missing_prerequisites_stop_the_job_before_any_agent(sandbox, monkeypatch, missing):
    sandbox.add_issue(1, "Add a feature file")
    f = sandbox.factory()
    if missing == "srt":
        f.sandbox.binary = "/nonexistent/srt"
    else:
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    job = await f.run_issue(1)
    await settle(f)
    job = f.store.get(job["id"])
    assert job["stage"] == "intake" and job["error"].startswith("sandbox: ")
    assert ("isn't installed" if missing == "srt" else "factory token") in job["error"]
    assert sandbox.calls() == [] and job["runs"][0]["status"] == "error"


async def test_a_repository_without_the_sandbox_is_never_loaded(sandbox, monkeypatch, capsys):
    from software_factory import machine
    from software_factory.config import ConfigError
    from software_factory.hub import Hub

    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")
    monkeypatch.setattr("uvicorn.run", lambda *args, **kwargs: None)
    # The one server still starts, for the machine's other repositories, and says why this one is left out.
    assert cli.main(["serve", "--foreground", "--repo", str(sandbox.repo)]) == 0
    assert "repo can't be served" in (err := capsys.readouterr().err) and "isn't installed" in err

    assert [r.name for r in machine.repos()] == ["repo"]
    hub = Hub()
    await hub.start()
    try:
        assert hub.factories == {} and "isn't installed" in hub.errors["repo"]
        assert hub.snapshot()["repos"][0]["state"] is None
        with pytest.raises(ConfigError, match="isn't installed"):
            hub.get("repo")
    finally:
        await hub.stop()


def test_token_command_saves_a_private_file(sandbox, monkeypatch, tmp_path):
    import io
    path = tmp_path / "home" / ".software-factory" / "oauth-token"
    cfg = sandbox.repo / "factory" / "config.toml"
    cfg.write_text(cfg.read_text().replace(str(tmp_path / "no-token-file"), str(path)))
    monkeypatch.setattr("sys.stdin", io.StringIO("sk-ant-oat01-saved\n"))
    assert cli.main(["token", "--repo", str(sandbox.repo)]) == 0
    assert path.read_text() == "sk-ant-oat01-saved\n" and path.stat().st_mode & 0o777 == 0o600
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    s = Sandbox(sandbox.factory().config)
    assert s.credentials() == {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-saved"}
    assert str(path.resolve()) in s.agent(tmp_path / "job", "01-x", role="intake", cwd=sandbox.repo,
                                          claude="claude").profile["filesystem"]["denyRead"]


def test_token_command_refuses_the_token_as_an_argument(sandbox, capsys, tmp_path):
    assert cli.main(["token", "--repo", str(sandbox.repo), "sk-ant-oat01-typed"]) == 2
    assert "shell history" in capsys.readouterr().err
    assert not (tmp_path / "no-token-file").exists()


def test_wrapped_arguments_survive_the_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_DIR", str(tmp_path))
    (tmp_path / "s.json").write_text("{}")
    tricky = ["it's", 'say "hi"', "$HOME `id` \\n", "line\nbreak", json.dumps({"prompt": "a 'b' \"c\""}), ""]
    launch = Launch(str(FAKE_BIN / "srt"), tmp_path / "s.json", tmp_path, dict(os.environ))
    cmd = launch.wrap(["python3", "-c", "import json, os, sys; print(json.dumps([os.environ['TMPDIR'], *sys.argv[1:]]))",
                       *tricky])
    out = subprocess.run(cmd, capture_output=True, text=True, check=True, env=launch.env).stdout
    assert json.loads(out) == [str(tmp_path), *tricky]


# ---- the real sandbox runtime ------------------------------------------------


# What a role serves to check `browser run`: a page to click and type in, and one that keeps an event stream open.
RUN_SERVER = '''import http.server, sys, time

PAGES = {
    "/run.html": "<button id=go onclick=\\"marker.textContent = 'clicked-' + 'marker'\\">Go</button><p id=marker></p>"
                 "<input id=field oninput=\\"mirror.textContent = 'mirror:' + this.value\\"><p id=mirror></p>",
    "/stream.html": "<div id=root></div><script>new EventSource('/events').onopen = () => "
                    "{ root.innerHTML = '<p id=live>stream-' + 'open</p>' }</script>",
}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/events":  # never ends
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            while True:
                self.wfile.write(b": still here\\n\\n")
                self.wfile.flush()
                time.sleep(1)
        body = PAGES.get(self.path, "").encode()
        self.send_response(200 if body else 404)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
'''


def _srt_works() -> bool:
    """srt is installed and can sandbox from here (not, say, from inside another sandbox)."""
    if shutil.which("srt") is None:
        return False
    try:
        return subprocess.run(["srt", "-c", "true"], capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


@pytest.mark.skipif(not _srt_works(), reason="needs a working sandbox runtime (srt)")
def test_real_srt_builder_profile(sandbox, monkeypatch, tmp_path):
    home = tmp_path / "home"
    (home / ".config" / "gh").mkdir(parents=True)
    (home / ".config" / "gh" / "hosts.yml").write_text("oauth_token: secret\n")
    real_home = os.environ["HOME"]
    monkeypatch.setenv("HOME", str(home))
    f = sandbox.factory()
    f.sandbox.binary = "srt"
    worktree = sandbox.repo / ".worktrees" / "001-x"
    sh(sandbox.repo, "git", "worktree", "add", "-q", "-b", "factory/001-x", str(worktree), "origin/main")
    common = (sandbox.repo / ".git").resolve()
    git_dirs = ((common / "worktrees" / "001-x").resolve(), common)
    job_dir = sandbox.repo / "factory" / "jobs" / "001-x"
    launch = f.sandbox.agent(job_dir, "01-builder", role="builder", cwd=worktree, claude="claude", git_dirs=git_dirs)

    def run(script: str) -> subprocess.CompletedProcess:
        return subprocess.run(launch.wrap(["bash", "-c", script]), cwd=worktree, env=launch.env,
                              capture_output=True, text=True, timeout=120)

    commit = run("echo hi > new.txt && git add new.txt && git commit -q -m sandboxed && touch $TMPDIR/ok")
    assert commit.returncode == 0, commit.stderr
    assert "sandboxed" in sh(sandbox.repo, "git", "log", "--oneline", "factory/001-x")
    assert run(f"cat {home}/.config/gh/hosts.yml").returncode != 0
    assert run(f"touch {sandbox.repo}/README.md").returncode != 0
    assert run(f"echo x > {common}/hooks/post-commit").returncode != 0
    assert run(f"echo x >> {common}/config").returncode != 0
    assert run("curl -sS -o /dev/null --max-time 20 https://github.com 2>&1 | grep -q 403").returncode == 0

    results = {}
    f.sandbox.self_test(tmp_path / "doctor", lambda label, ok, detail: results.__setitem__(label, (ok, detail)))
    assert all(ok for ok, _ in results.values()), results

    # Local ports: closed by default, open for a role in [sandbox] loopback (a dev server and a client of it).
    serve = ("python3 -m http.server 58731 --bind 127.0.0.1 >/dev/null 2>&1 & pid=$!; "
             "for i in $(seq 40); do curl -s -o /dev/null --max-time 2 http://127.0.0.1:58731/ && break; sleep 0.25; done; "
             "curl -s -o /dev/null --max-time 2 http://127.0.0.1:58731/; code=$?; kill $pid; exit $code")
    assert run(serve).returncode != 0
    f.sandbox.loopback = ["builder"]
    launch = f.sandbox.agent(job_dir, "02-builder", role="builder", cwd=worktree, claude="claude", git_dirs=git_dirs)
    assert launch.profile["network"]["allowLocalBinding"] is True
    opened = run(serve)
    assert opened.returncode == 0, opened.stderr
    assert run("curl -sS -o /dev/null --max-time 20 https://github.com 2>&1 | grep -q 403").returncode == 0

    # With a browser installed, the role loads its own server's page in it, inside the same sandbox.
    monkeypatch.setenv("HOME", real_home)  # Playwright's browsers are in the real home folder
    if find_browser() is None:
        return
    f.sandbox.loopback = ["builder"]
    launch = f.sandbox.agent(job_dir, "03-builder", role="builder", cwd=worktree, claude="claude", git_dirs=git_dirs)
    browser = f.sandbox.browser_command(job_dir)
    (worktree / "page.html").write_text("<h1 id=t>static</h1><script>t.textContent = 'rendered ' + (6 * 7)</script>\n")
    page = run("python3 -m http.server 58732 --bind 127.0.0.1 >/dev/null 2>&1 & pid=$!; sleep 1; "
               f"{browser} --virtual-time-budget=2000 --dump-dom http://127.0.0.1:58732/page.html 2>/dev/null; "
               f"{browser} --timeout=8000 --screenshot=$TMPDIR/page.png http://127.0.0.1:58732/page.html 2>/dev/null; "
               f"{browser} --dump-dom https://example.com 2>&1 | grep -c 'Example Domain'; "
               "kill $pid; test -s $TMPDIR/page.png")
    assert page.returncode == 0 and '<h1 id="t">rendered 42</h1>' in page.stdout, page.stderr
    assert page.stdout.rstrip().endswith("\n0")  # the internet isn't reachable through it

    # `browser run` drives one session: click and type, a page with an open event stream, a missing element.
    (worktree / "serve.py").write_text(RUN_SERVER)

    def served(command: str) -> tuple[subprocess.CompletedProcess, float]:
        start = time.monotonic()
        res = run("python3 serve.py 58733 >/dev/null 2>&1 & pid=$!; "
                  "for i in $(seq 40); do curl -s -o /dev/null --max-time 1 http://127.0.0.1:58733/run.html && break; "
                  f"sleep 0.25; done; {command}; code=$?; kill $pid; exit $code")
        return res, time.monotonic() - start

    url = "http://127.0.0.1:58733"
    clicked, _ = served(f"{browser} run goto {url}/run.html wait '#go' click '#go' type '#field' 'it'\"'\"'s typed' "
                        "screenshot $TMPDIR/run.png dom")
    assert clicked.returncode == 0, clicked.stderr
    assert '<p id="marker">clicked-marker</p>' in clicked.stdout and "mirror:it's typed" in clicked.stdout
    shot = (job_dir / "tmp" / "run.png").read_bytes()
    assert shot.startswith(b"\x89PNG\r\n\x1a\n") and len(shot) > 100
    streamed, seconds = served(f"{browser} run goto {url}/stream.html wait '#live' dom")
    assert streamed.returncode == 0 and seconds < 20, (streamed.stderr, seconds)
    assert '<p id="live">stream-open</p>' in streamed.stdout
    missing, seconds = served(f"{browser} run --wait=3 goto {url}/run.html wait '#never'")
    assert missing.returncode == 1 and seconds < 15, (missing.stderr, seconds)
    assert "step 2" in missing.stderr and "#never" in missing.stderr
    # ... and it reaches no more than the one-shot calls do.
    assert "Example Domain" not in run(f"{browser} run goto https://example.com dom").stdout
    names = [n for n in os.listdir(real_home) if not n.startswith(".") and len(n) >= 4]
    listing = run(f"{browser} run goto file://{real_home} dom").stdout
    assert "Index of" not in listing and not [n for n in names if n in listing]

    # The factory's own Python in a folder directly in the home folder: [sandbox] python still gives `browser run`.
    from software_factory.sandbox import query_python
    python = next((c for c in (sys.executable, shutil.which("python3")) if c and query_python(c).executable), None)
    if python is None:
        return
    f.sandbox.python_setting = python
    monkeypatch.setattr(sys, "executable", str(Path(real_home) / "python" / "bin" / "python3"))
    monkeypatch.setattr(sys, "base_prefix", str(Path(real_home) / "python"))
    launch = f.sandbox.agent(job_dir, "04-builder", role="builder", cwd=worktree, claude="claude", git_dirs=git_dirs)
    assert f.sandbox.browser_status().python == query_python(python).executable
    configured, _ = served(f"{browser} run goto {url}/run.html wait '#go' dom")
    assert configured.returncode == 0 and 'id="go"' in configured.stdout, configured.stderr
