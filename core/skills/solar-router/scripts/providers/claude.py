import json
import os
import shlex
import subprocess

from cli_permissions import Finding, MCP_READ_TOOLS, MCP_SERVER, MISSING, mcp_registered, read_json, rule_list, solar_read_tools_declare_read_only, unknown
from .base import BaseProvider, SOLAR_ROOT, SOLAR_WORKSPACE, env_int


# Read-only GitHub commands that run outside Claude's sandbox, with the user's own login (`gh`
# keeps its token in the macOS keychain, which the sandbox hides). Narrow on purpose: an excluded
# command has the user's full access, so only whole read verbs are listed. Not `gh api` with a
# wildcard (it takes `-X POST`, `--input`, a path that climbs out of the endpoint) and not
# `git ls-remote *` (`--upload-pack=<cmd>` and `ext::` run a program). The exact `gh api rate_limit`
# has no wildcard, so nothing can be appended to it. Git over HTTPS stays inside the sandbox.
GITHUB_READ_COMMANDS = ["gh issue list *", "gh issue view *", "gh pr list *", "gh pr view *", "gh pr checks *",
                        "gh run list *", "gh run view *", "gh api rate_limit"]


def native_sandbox_settings() -> dict:
    """Claude's own protections, switched on for a task.

    `acceptEdits` keeps Write and Edit inside the folder the client starts in; with
    `bypassPermissions` they wrote anywhere. `sandbox.enabled` confines what the shell can
    write, and `allowUnsandboxedCommands: false` removes the way out of that sandbox.
    `failIfUnavailable` stops the run when the sandbox cannot start (Linux without bubblewrap
    or socat); without it Claude only warns and runs the shell unconfined. The allow list names
    what a non-interactive run cannot ask for: the Solar MCP, web access and reading the
    framework, which lives outside the workspace. The root is absolute, so the rule starts
    with two slashes (`Read(//path/**)`); with one it would be relative to the project.
    GitHub: `gh` needs the user's keychain token and `trustd`, both hidden by the sandbox, so
    host allow lists do not fix it (reported by Claude Code users; confirm with the one-off task). The read-only
    commands in GITHUB_READ_COMMANDS are excluded from the sandbox and pre-allowed, so an
    unattended run can use them; everything else stays sandboxed.
    """
    return {
        "sandbox": {"enabled": True, "autoAllowBashIfSandboxed": True, "allowUnsandboxedCommands": False,
                    "failIfUnavailable": True,
                    "excludedCommands": list(GITHUB_READ_COMMANDS)},
        "permissions": {"allow": ["mcp__solar", "WebSearch", "WebFetch", f"Read(//{str(SOLAR_ROOT).lstrip('/')}/**)",
                                  *[f"Bash({c})" for c in GITHUB_READ_COMMANDS]]},
    }


class ClaudeProvider(BaseProvider):
    name = "claude"
    last_usage: dict | None = None

    def build_default_cmd(self) -> str:
        # Exotic installs can override the whole command with SOLAR_ROUTER_CLAUDE_CMD.
        settings = shlex.quote(json.dumps(native_sandbox_settings(), separators=(",", ":")))
        return f"claude -p --permission-mode acceptEdits --settings {settings} --no-session-persistence"

    def static_network_check(self, home, workspace):
        if os.getenv("SOLAR_ROUTER_CLAUDE_CMD") or os.getenv("SOLAR_AI_CLAUDE_CMD"):
            return {"status": "unknown", "detail": "the launch command is overridden; Solar does not know its sandbox", "where": "SOLAR_ROUTER_CLAUDE_CMD"}
        excluded = native_sandbox_settings()["sandbox"].get("excludedCommands", [])
        if all(c in excluded for c in GITHUB_READ_COMMANDS):
            return {"status": "ok", "detail": "read-only gh commands run outside the sandbox with your login (sandbox.excludedCommands)", "where": "providers/claude.py GITHUB_READ_COMMANDS"}
        return {"status": "blocked", "detail": "the shell has no network and no keychain", "where": "providers/claude.py GITHUB_READ_COMMANDS"}

    def ask_prefix(self):
        return ["-p", "--no-session-persistence"]

    def read_only_args(self, cwd):
        return ["--permission-mode", "plan"], "--permission-mode plan"

    def ask_separator(self):
        return ["--"]

    def static_permission_checks(self, home, workspace):
        """Claude decides by `permissions.allow`/`deny` rules across its settings files."""
        registered = mcp_registered([home / ".claude.json", workspace / ".mcp.json"], project=workspace)
        if registered is False:
            return [Finding(self.name, "mcp_read", MISSING, "static",
                            f"the {MCP_SERVER} MCP server is not registered for Claude",
                            setting=f"mcpServers.{MCP_SERVER}", file=str(home / ".claude.json"),
                            fix="run: solar mcp install --clients claude")]
        files = [home / ".claude" / "settings.json", workspace / ".claude" / "settings.json",
                 workspace / ".claude" / "settings.local.json"]
        found = [(f, (read_json(f) or {}).get("permissions") or {}) for f in files]
        prefix = f"mcp__{MCP_SERVER}"
        tools = [f"{prefix}__{tool}" for tool in MCP_READ_TOOLS]

        def covers(entries, tool):
            return any(isinstance(e, str) and e in (prefix, f"{prefix}__*", tool) for e in entries)

        for source, perms in found:
            denied = [t for t in tools if covers(rule_list(perms, "deny"), t)]
            if denied:
                break
        if denied:
            return [Finding(self.name, "mcp_read", MISSING, "static", f"denied: {', '.join(denied)}",
                            setting="permissions.deny", file=str(source),
                            fix=f"remove the rule matching {', '.join(denied)} from permissions.deny")]
        declared = solar_read_tools_declare_read_only()
        if declared is None:
            return [unknown(self.name, "mcp_read", "could not read the Solar MCP server's tool table; run the probe")]
        if not declared:
            return [Finding(self.name, "mcp_read", MISSING, "static",
                            "Claude's plan mode runs only MCP tools that declare readOnlyHint, and this Solar's read tools do not",
                            setting="annotations.readOnlyHint on solar_search and solar_docs",
                            file="core/skills/solar-mcp/scripts/mcp_server.py",
                            fix="update Solar (the server must declare readOnlyHint); permissions.allow rules do not lift plan mode")]
        return [unknown(self.name, "mcp_read",
                        "the Solar MCP read tools declare readOnlyHint; run the probe to confirm the call reaches the server")]

    def stream(self, prompt: str, *, review=None, state_home=None):
        if review is not None:
            yield from self.stream_review(**review)
            return
        """Stream token-by-token using --include-partial-messages."""
        self.log_prompt(prompt, " --output-format stream-json --include-partial-messages")
        new_key = "SOLAR_ROUTER_CLAUDE_CMD"
        old_key = "SOLAR_AI_CLAUDE_CMD"
        raw = (os.getenv(new_key) or os.getenv(old_key) or self.build_default_cmd()).strip()
        if "--output-format" not in raw:
            raw += " --output-format stream-json --verbose"
        if "--include-partial-messages" not in raw:
            raw += " --include-partial-messages"
        parts = shlex.split(raw)
        parts[0] = self.resolve_binary(parts[0])
        cmd = self.assemble(parts, prompt, state_home=state_home)

        env = self.prepare_env(os.environ.copy())
        timeout_sec = env_int("SOLAR_ROUTER_TIMEOUT_SEC", 300)

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=self.get_cwd(),
            env=env,
        )

        full_text: list[str] = []
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                event_type = event.get("type")
                if event_type == "stream_event":
                    inner = event.get("event", {})
                    if inner.get("type") == "content_block_delta":
                        delta = inner.get("delta", {})
                        if delta.get("type") == "text_delta":
                            text = delta.get("text", "")
                            if text:
                                full_text.append(text)
                                yield text
                elif event_type == "result":
                    usage = event.get("usage")
                    if isinstance(usage, dict):
                        self.last_usage = {
                            "input_tokens": usage.get("input_tokens", 0),
                            "output_tokens": usage.get("output_tokens", 0),
                            "cached_input_tokens": usage.get("cache_read_input_tokens", 0),
                        }
                    if not full_text:
                        result = event.get("result", "")
                        if result:
                            full_text.append(result)
                            yield result

            proc.wait(timeout=timeout_sec)
            if proc.returncode != 0:
                stderr = proc.stderr.read().strip()  # type: ignore[union-attr]
                raise RuntimeError(stderr or "provider returned non-zero")
            if not full_text:
                # Exit 0 and nothing to show: keep what the client said on stderr (#142).
                raise RuntimeError(self._empty_output_error(self._read_stderr_bounded(proc.stderr), "", [prompt]))
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError("provider timed out")
