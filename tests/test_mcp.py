from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import settle
from software_factory import cli, roles
from software_factory.claude import build_command
from software_factory.config import ConfigError

SERVERS = {"mcpServers": {
    "docs": {"type": "http", "url": "https://mcp.docs.example.com/mcp"},
    "local": {"command": "/usr/bin/python3", "args": ["server.py"]},
}}


def configure(f, tools: dict, servers: dict | None = SERVERS, path: str = "factory/mcp.json") -> None:
    if servers is not None:
        (f.paths.repo / path).write_text(json.dumps(servers))
    f.config.data["mcp"] = {"config": path, "tools": tools}


def srt_calls(sandbox) -> dict[str, dict]:
    path = sandbox.claude_dir / "srt.jsonl"
    calls = [json.loads(line) for line in path.read_text().splitlines()]
    return {Path(c["settings_path"]).stem: c["settings"] for c in calls}


async def test_only_the_configured_roles_get_their_mcp_tools(sandbox):
    sandbox.add_issue(1, "Add a feature file")
    f = sandbox.factory()
    configure(f, {"builder": ["mcp__docs", "mcp__local__run"]})
    job = await f.run_issue(1)
    await settle(f)
    job = f.store.get(job["id"])
    assert job["stage"] == "approved", job.get("error")

    mcp_file = str((f.paths.repo / "factory" / "mcp.json").resolve())
    profiles = srt_calls(sandbox)
    for call, run in zip(sandbox.calls(), [r for r in job["runs"] if r["kind"] == "agent"]):
        assert call["strict_mcp"], "no agent ever loads a .mcp.json from the branch or the user"
        tools = call["agents"][call["role"]]["tools"]
        domains = profiles[run["id"]]["network"]["allowedDomains"]
        if call["role"] == "builder":
            assert call["mcp_config"] == mcp_file
            assert {"mcp__docs", "mcp__local__run"} <= set(tools) and "mcp__docs" in call["allowed"]
            assert "mcp.docs.example.com" in domains
        else:
            assert call["mcp_config"] is None
            assert not any(t.startswith("mcp__") for t in tools)
            assert "mcp.docs.example.com" not in domains


def test_mcp_flags_end_before_the_variadic_tool_lists(sandbox):
    f = sandbox.factory()
    configure(f, {"reviewer-code": ["mcp__local"]})
    spec = roles.agent_spec(f.config, "reviewer-code", "haiku", None)
    cmd = build_command("claude", spec, "s", False, [], [])
    i = cmd.index("--mcp-config")
    assert cmd[i + 1] == str(spec.mcp_config) and cmd[i + 2] == "--strict-mcp-config"
    assert spec.mcp_hosts == []
    plain = build_command("claude", roles.agent_spec(f.config, "intake", "haiku", None), "s", False, [], [])
    assert "--strict-mcp-config" in plain and "--mcp-config" not in plain


@pytest.mark.parametrize("tools, servers, path, message", [
    ({"bilder": ["mcp__docs"]}, SERVERS, "factory/mcp.json", "unknown roles: bilder"),
    ({"builder": ["Bash"]}, SERVERS, "factory/mcp.json", "not MCP tool names: Bash"),
    ({"builder": ["mcp__nope"]}, SERVERS, "factory/mcp.json", "aren't in mcp.json: nope"),
    ({"builder": ["mcp__docs"]}, None, "factory/missing.json", "doesn't exist"),
    ({"builder": ["mcp__docs"]}, None, "", "names no servers file"),
])
def test_bad_mcp_config_is_refused(sandbox, tools, servers, path, message):
    f = sandbox.factory()
    configure(f, tools, servers, path)
    with pytest.raises(ConfigError, match=message):
        roles.agent_spec(f.config, "builder", "sonnet", f.paths.repo)


def test_doctor_reports_the_mcp_config(sandbox, capsys, monkeypatch):
    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")  # keep the sandbox self-test out of this
    cfg = sandbox.repo / "factory" / "config.toml"
    (sandbox.repo / "factory" / "mcp.json").write_text(json.dumps(SERVERS))
    cfg.write_text(cfg.read_text() + '\n[mcp]\nconfig = "factory/mcp.json"\n[mcp.tools]\nbuilder = ["mcp__docs"]\n')
    cli.main(["doctor", "--repo", str(sandbox.repo)])
    assert "ok    [mcp] config: builder: mcp__docs (hosts mcp.docs.example.com)" in capsys.readouterr().out
    cfg.write_text(cfg.read_text().replace('builder = ["mcp__docs"]', 'builder = ["mcp__gone"]'))
    cli.main(["doctor", "--repo", str(sandbox.repo)])
    assert "FAIL  [mcp] config: [mcp.tools] names servers that aren't in mcp.json: gone" in capsys.readouterr().out


def test_doctor_validates_escalate_paths(sandbox, capsys, monkeypatch):
    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")  # keep the sandbox self-test out of this
    cfg = sandbox.repo / "factory" / "config.toml"
    cli.main(["doctor", "--repo", str(sandbox.repo)])
    assert "ok    escalate_paths: " in capsys.readouterr().out
    # A top-level key has to come before the config's first [table].
    cfg.write_text('escalate_paths = "uv.lock"\n' + cfg.read_text())
    assert cli.main(["doctor", "--repo", str(sandbox.repo)]) != 0
    assert "FAIL  escalate_paths: escalate_paths must be a list of strings" in capsys.readouterr().out


def test_doctor_fails_a_bad_fallback_models_table(sandbox, capsys, monkeypatch):
    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")  # keep the sandbox self-test out of this
    cfg = sandbox.repo / "factory" / "config.toml"
    cfg.write_text(cfg.read_text() + '\n[fallback_models]\nbuilder = ["a,b"]\n')
    assert cli.main(["doctor", "--repo", str(sandbox.repo)]) != 0
    out = capsys.readouterr().out
    assert "FAIL  factory/config.toml: [fallback_models] builder: 'a,b' isn't a model name" in out


def test_doctor_validates_forbidden_paths_and_claude_extra_args(sandbox, capsys, monkeypatch):
    monkeypatch.setenv("FACTORY_SRT", "/nonexistent/srt")  # keep the sandbox self-test out of this
    cfg = sandbox.repo / "factory" / "config.toml"
    original = cfg.read_text()
    cli.main(["doctor", "--repo", str(sandbox.repo)])
    out = capsys.readouterr().out
    assert "ok    forbidden_paths: 5 pattern(s)" in out and "ok    [claude] extra_args: none" in out
    cfg.write_text('forbidden_paths = ".claude/*"\n' + original
                   + '\n[claude]\nextra_args = ["--setting-sources", "project"]\n')
    assert cli.main(["doctor", "--repo", str(sandbox.repo)]) != 0
    out = capsys.readouterr().out
    assert "FAIL  forbidden_paths: forbidden_paths must be a list of strings" in out
    assert ("FAIL  [claude] extra_args: [claude] extra_args may not contain '--setting-sources': "
            "the factory always passes --setting-sources user") in out
