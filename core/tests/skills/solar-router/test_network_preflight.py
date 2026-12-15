"""GitHub network preflight: static, per client, no model call."""
import json
import os
from pathlib import Path
from unittest.mock import patch

import network_preflight
from providers.agent import AgentProvider
from providers.agy import AgyProvider
from providers.claude import ClaudeProvider, native_sandbox_settings
from providers.codex import CodexProvider


def test_claude_default_sandbox_allows_only_github(tmp_path):
    sandbox = native_sandbox_settings()["sandbox"]
    assert sandbox["network"]["allowedDomains"] == ["github.com", "api.github.com"]
    assert sandbox["allowUnsandboxedCommands"] is False and sandbox["enabled"] is True
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("SOLAR_ROUTER_CLAUDE_CMD", None)
        os.environ.pop("SOLAR_AI_CLAUDE_CMD", None)
        assert ClaudeProvider().static_network_check(tmp_path, tmp_path)["status"] == "ok"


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


def test_agy_is_blocked_and_says_where_to_route(tmp_path):
    row = AgyProvider().static_network_check(tmp_path, tmp_path)
    assert row["status"] == "blocked" and "codex" in row["where"]


def test_main_exits_1_when_a_client_is_blocked(capsys):
    blocked = [{"provider": "agy", "status": "blocked", "detail": "d", "where": "w"}]
    with patch.object(network_preflight, "rows", return_value=blocked):
        assert network_preflight.main([]) == 1
    assert "❌ agy" in capsys.readouterr().out
    ok = [{"provider": "codex", "status": "ok", "detail": "d", "where": ""}]
    with patch.object(network_preflight, "rows", return_value=ok):
        assert network_preflight.main(["--json"]) == 0
