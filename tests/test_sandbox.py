from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from conftest import FAKE_BIN, TOKEN, settle, sh
from software_factory import cli
from software_factory.sandbox import Launch, Sandbox


def srt_calls(sandbox) -> list[dict]:
    path = sandbox.claude_dir / "srt.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def test_agents_and_gate_run_in_their_own_profiles(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    f = sandbox.factory()
    job = await f.run_issue(1)
    await settle(f)
    job = f.store.get(job["id"])
    assert job["stage"] == "approved", job.get("error")

    launches = srt_calls(sandbox)
    by_name = {Path(c["settings_path"]).stem: c for c in launches}
    runs = {r["id"]: r for r in job["runs"]}
    assert set(by_name) == set(runs), "every agent and gate run went through srt"

    home = str(Path.home().resolve())
    worktree = str(Path(job["worktree"]).resolve())
    job_dir = f.job_dir(job).resolve()
    for name, call in by_name.items():
        fs, net = call["settings"]["filesystem"], call["settings"]["network"]["allowedDomains"]
        assert home in fs["denyRead"]
        assert not any("github" in d for d in net)
        assert "GH_TOKEN" not in call["env"] and "FAKE_GH_STATE" not in call["env"]
        agent = runs[name]["agent"]
        if agent == "gate":
            assert "api.anthropic.com" not in net
            assert worktree in fs["allowWrite"]
            assert "CLAUDE_CODE_OAUTH_TOKEN" not in call["env"]
        else:
            assert "api.anthropic.com" in net
            assert str(job_dir / "claude") in fs["allowWrite"]
            assert (worktree in fs["allowWrite"]) == (agent == "builder"), name
            assert not any(".git" in p for p in fs["allowWrite"]) or agent == "builder"
            assert not any(p.endswith("/.git/hooks") or p.endswith("/.git/config") for p in fs["allowWrite"])

    for call in sandbox.calls():
        assert call["has_token"]
        assert call["env"]["CLAUDE_CONFIG_DIR"] == str(job_dir / "claude")
        assert call["env"]["TMPDIR"] == call["env"]["CLAUDE_CODE_TMPDIR"] == str(job_dir / "tmp")
        assert call["env"]["FAKE_GH_STATE"] is None
        assert call["env"]["GIT_CONFIG_GLOBAL"].startswith(str(job_dir / "sandbox"))
        assert "Sandbox: you run in an OS sandbox" in call["prompt"]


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
