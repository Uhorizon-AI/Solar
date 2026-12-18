"""GitHub network preflight: static, per client, no model call."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import network_preflight
from providers.agent import AgentProvider
from providers.agy import AgyProvider, native_sandbox_settings as native_agy_settings
from providers.claude import ClaudeProvider, native_sandbox_settings
from providers.codex import CodexProvider


def test_claude_default_sandbox_excludes_only_read_only_github_commands(tmp_path):
    settings = native_sandbox_settings()
    sandbox = settings["sandbox"]
    assert "gh issue list *" in sandbox["excludedCommands"]
    for risky in ("merge", "push", "delete", "create", "edit", "close"):
        assert not any(risky in c for c in sandbox["excludedCommands"]), risky
    # A wildcard must come after a whole read verb. `gh api` and `git` take options that write
    # (`-X POST`, `--input`) or run a program (`--upload-pack`, `ext::`), so they only appear exact.
    for pattern in sandbox["excludedCommands"]:
        if pattern.endswith("*"):
            assert pattern.startswith(("gh issue ", "gh pr ", "gh run ")) and pattern.endswith((" list *", " view *", " checks *")), pattern
        else:
            assert pattern == "gh api rate_limit", pattern
        assert not pattern.startswith("git "), pattern
    assert all(f"Bash({c})" in settings["permissions"]["allow"] for c in sandbox["excludedCommands"])
    assert sandbox["allowUnsandboxedCommands"] is False and sandbox["enabled"] is True
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SOLAR_ROUTER_CLAUDE_CMD", None)
        os.environ.pop("SOLAR_AI_CLAUDE_CMD", None)
        assert ClaudeProvider().static_network_check(tmp_path, tmp_path)["status"] == "ok"


def test_codex_and_cursor_command_override_is_unknown(tmp_path):
    for var, provider in (("SOLAR_ROUTER_CODEX_CMD", CodexProvider), ("SOLAR_AI_AGENT_CMD", AgentProvider)):
        with patch.dict(os.environ, {var: "x"}):
            assert provider().static_network_check(tmp_path, tmp_path)["status"] == "unknown", var


def test_agy_drops_inherited_github_tokens_when_the_dir_is_set(tmp_path):
    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    (gh_dir / "hosts.yml").write_text("github.com: {}\n")
    inherited = {n: "sentinel-" + n for n in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")}
    with patch.dict(os.environ, _agy_env(SOLAR_ROUTER_GH_CONFIG_DIR=str(gh_dir)), clear=True):
        env = AgyProvider().prepare_env({**inherited, "KEEP": "1"})
    assert env["GH_CONFIG_DIR"] == str(gh_dir) and env["KEEP"] == "1"
    assert not any(n in env for n in inherited)
    with patch.dict(os.environ, _agy_env(), clear=True):  # no dir: the environment is left alone
        assert AgyProvider().prepare_env(dict(inherited))["GH_TOKEN"] == "sentinel-GH_TOKEN"


def test_agy_says_when_the_dir_is_set_but_ignored(tmp_path):
    with patch.dict(os.environ, _agy_env(SOLAR_ROUTER_GH_CONFIG_DIR="relative/dir"), clear=True):
        assert "ignored" in AgyProvider().static_network_check(tmp_path, tmp_path)["detail"]
    with patch.dict(os.environ, _agy_env(), clear=True):
        assert "ignored" not in AgyProvider().static_network_check(tmp_path, tmp_path)["detail"]


def test_claude_command_override_is_unknown(tmp_path):
    with patch.dict(os.environ, {"SOLAR_ROUTER_CLAUDE_CMD": "claude -p"}):
        assert ClaudeProvider().static_network_check(tmp_path, tmp_path)["status"] == "unknown"


def test_codex_needs_network_access_in_config(tmp_path):
    with patch.dict(os.environ, {"CODEX_HOME": str(tmp_path)}):
        (tmp_path / "config.toml").write_text('sandbox_mode = "workspace-write"\n')
        assert CodexProvider().static_network_check(tmp_path, tmp_path)["status"] == "blocked"
        (tmp_path / "config.toml").write_text("[sandbox_workspace_write]\nnetwork_access = true\n")
        assert CodexProvider().static_network_check(tmp_path, tmp_path)["status"] == "ok"


def test_cursor_needs_both_hosts_in_sandbox_json(tmp_path):
    (tmp_path / ".cursor").mkdir()
    sandbox = tmp_path / ".cursor" / "sandbox.json"
    assert AgentProvider().static_network_check(tmp_path, tmp_path / "ws")["status"] == "blocked"
    sandbox.write_text(json.dumps({"networkPolicy": {"allow": ["github.com"]}}))
    row = AgentProvider().static_network_check(tmp_path, tmp_path / "ws")
    assert row["status"] == "blocked" and "api.github.com" in row["detail"]
    sandbox.write_text(json.dumps({"networkPolicy": {"allow": ["github.com", "api.github.com"]}}))
    assert AgentProvider().static_network_check(tmp_path, tmp_path / "ws")["status"] == "ok"


def _agy_env(**extra):
    env = {k: v for k, v in os.environ.items() if k not in ("SOLAR_ROUTER_GH_CONFIG_DIR", "SOLAR_ROUTER_AGY_CMD", "SOLAR_AI_AGY_CMD")}
    env.update(extra)
    return env


def test_agy_is_blocked_without_a_gh_config_dir(tmp_path):
    with patch.dict(os.environ, _agy_env(), clear=True):
        row = AgyProvider().static_network_check(tmp_path, tmp_path)
        assert row["status"] == "blocked" and "SOLAR_ROUTER_GH_CONFIG_DIR" in row["where"]
        assert "read_url(github.com)" not in json.dumps(native_agy_settings())
        assert "GH_CONFIG_DIR" not in AgyProvider().prepare_env({})


def test_agy_with_a_gh_config_dir_gets_network_read_access_and_the_path_only(tmp_path):
    (tmp_path / "hosts.yml").write_text("github.com:\n  oauth_token: SENTINEL-NOT-TO-LEAK\n")
    with patch.dict(os.environ, _agy_env(SOLAR_ROUTER_GH_CONFIG_DIR=str(tmp_path)), clear=True):
        assert AgyProvider().static_network_check(tmp_path, tmp_path)["status"] == "ok"
        allow = native_agy_settings()["permissions"]["allow"]
        assert "read_url(github.com)" in allow and f"read_file({tmp_path})" in allow
        assert AgyProvider().prepare_env({})["GH_CONFIG_DIR"] == str(tmp_path)
        everything = json.dumps(native_agy_settings()) + json.dumps(AgyProvider().prepare_env({})) + AgyProvider().build_default_cmd()
        assert "SENTINEL-NOT-TO-LEAK" not in everything  # Solar never opens hosts.yml


def test_agy_ignores_a_relative_missing_or_empty_gh_config_dir(tmp_path):
    for value in ("relative/dir", str(tmp_path / "missing"), str(tmp_path)):  # tmp_path has no hosts.yml
        with patch.dict(os.environ, _agy_env(SOLAR_ROUTER_GH_CONFIG_DIR=value), clear=True):
            assert AgyProvider().static_network_check(tmp_path, tmp_path)["status"] == "blocked", value
            assert "GH_CONFIG_DIR" not in AgyProvider().prepare_env({})


def test_agy_command_override_is_unknown(tmp_path):
    with patch.dict(os.environ, _agy_env(SOLAR_ROUTER_AGY_CMD="agy --sandbox"), clear=True):
        assert AgyProvider().static_network_check(tmp_path, tmp_path)["status"] == "unknown"


def test_main_exits_1_when_a_client_is_blocked(capsys):
    blocked = [{"provider": "agy", "status": "blocked", "detail": "d", "where": "w"}]
    with patch.object(network_preflight, "rows", return_value=blocked):
        assert network_preflight.main([]) == 1
    assert "❌ agy" in capsys.readouterr().out
    ok = [{"provider": "codex", "status": "ok", "detail": "d", "where": ""}]
    with patch.object(network_preflight, "rows", return_value=ok):
        assert network_preflight.main(["--json"]) == 0
