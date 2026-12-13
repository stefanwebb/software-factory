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
from software_factory.sandbox import Launch, Sandbox, find_browser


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
    python = str(Path(sys.executable).resolve().parent)
    for name, call in by_name.items():
        browser_role = runs[name]["agent"] in ("builder", "reviewer-code")
        reads = call["settings"]["filesystem"]["allowRead"]
        assert (str(chrome.parent.resolve()) in reads) == browser_role, name
        assert (python in reads) == browser_role, name


def test_no_browser_when_its_python_would_open_the_home_folder(sandbox, tmp_path, monkeypatch, capsys):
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
    assert f"note  headless browser for those roles: {(FAKE_BIN / 'gh').resolve()}" in capsys.readouterr().out

    # A Python installed into the home folder, a folder directly in it, or above it: the roles get no browser.
    for executable, prefix in ((uv / "bin" / "python3", home / ".local"), (home / "python3", uv),
                               (uv / "bin" / "python3", home), (uv / "bin" / "python3", tmp_path)):
        monkeypatch.setattr(sys, "executable", str(executable))
        monkeypatch.setattr(sys, "base_prefix", str(prefix))
        folders, reason = python_reads()
        assert folders == [] and "would open too much of your home folder" in reason, (executable, prefix)
        assert f.sandbox.browser("builder") is None
    launch = f.sandbox.agent(tmp_path / "job", "01-builder", role="builder", cwd=sandbox.repo, claude="claude",
                             git_dirs=(sandbox.repo / ".git", sandbox.repo / ".git"))
    assert str(tmp_path.resolve()) not in launch.profile["filesystem"]["allowRead"]
    assert not (tmp_path / "job" / "sandbox" / "browser").exists()
    assert cli.main(["doctor", "--repo", str(sandbox.repo)]) == code  # a warning, not a failed check
    out = capsys.readouterr().out
    assert ("warn  The [sandbox] loopback roles (builder) have no headless browser: the factory's Python is in "
            in out)
    assert "Run the factory from a Python that isn't your home folder" in out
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

    # No browser at all: missing, with both fixes.
    status = box(browser=str(tmp_path / "missing")).browser_status()
    assert (status.state, status.roles, status.binary) == ("missing", roles, None)
    assert status.reason == "none was found on this machine"
    assert status.message == ("The [sandbox] loopback roles (builder, reviewer-ux) have no headless browser: none was "
                              "found on this machine. Set [sandbox] browser to a Chromium-family binary, or run "
                              "`npx playwright install chromium`.")
    assert box().browser_status().state == "missing"  # nothing set, and nothing in Playwright's cache
    assert box().browser("builder") is None

    # A browser, but the factory's Python is in a folder directly in the home folder: withheld.
    home = tmp_path / "home"
    python = home / ".local" / "bin" / "python3"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sys, "executable", str(python))
    monkeypatch.setattr(sys, "base_prefix", str(home / ".local"))
    withheld = box(browser=str(FAKE_BIN / "gh"))
    status = withheld.browser_status()
    assert (status.state, status.binary) == ("withheld", None)
    assert status.reason == sandbox_mod.python_reads()[1] and "would open too much of your home folder" in status.reason
    assert status.message.startswith("The [sandbox] loopback roles (builder, reviewer-ux) have no headless browser: "
                                      f"{status.reason}. Run the factory from a Python that isn't your home folder")
    assert status.prompt_line.startswith(f"Headless browser: none, because {status.reason}. The operator has been told.")
    assert all(withheld.browser(role) is None for role in roles)
    assert box(browser=str(tmp_path / "missing")).browser_status().state == "missing"  # missing wins over withheld
    assert status.to_dict() == {"state": "withheld", "roles": roles, "binary": None, "reason": status.reason,
                                "remedy": status.remedy, "message": status.message}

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
    assert cli.main(["serve", "--repo", str(sandbox.repo)]) == 0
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
