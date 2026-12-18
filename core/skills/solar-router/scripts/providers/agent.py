import json
import os
import shlex
import subprocess

from cli_permissions import (Finding, MCP_READ_TOOLS, MCP_SERVER, MISSING, OK,
                             mcp_registered, read_json, rule_list, unknown)
from .base import BaseProvider, SOLAR_WORKSPACE, env_int


class AgentProvider(BaseProvider):
    name = "agent"
    last_usage: dict | None = None

    def build_default_cmd(self) -> str:
        # Cursor Agent CLI: -C was removed; use --workspace. --trust avoids
        # interactive workspace prompts in -p/headless mode. No `-f`: it runs every command
        # outside Cursor's sandbox, so `--sandbox enabled` has to stand on its own.
        return (
            f"agent -p --sandbox enabled --approve-mcps --trust --workspace {shlex.quote(str(SOLAR_WORKSPACE))}"
        )

    def ask_prefix(self):
        return ["-p", "--trust"]

    def ask_separator(self):
        return ["--"]

    def read_only_args(self, cwd):
        return ["--mode", "ask", "--workspace", str(cwd)], "--mode ask"

    def static_network_check(self, home, workspace):
        """Cursor's sandbox allows only the hosts in `networkPolicy.allow` of `.cursor/sandbox.json`."""
        from .base import GITHUB_HOSTS
        if os.getenv("SOLAR_ROUTER_AGENT_CMD") or os.getenv("SOLAR_AI_AGENT_CMD"):
            return {"status": "unknown", "detail": "the launch command is overridden; Solar does not know its sandbox", "where": "SOLAR_ROUTER_AGENT_CMD"}
        files = [workspace / ".cursor" / "sandbox.json", home / ".cursor" / "sandbox.json"]
        allowed = set()
        for path in files:
            policy = (read_json(path) or {}).get("networkPolicy")
            if isinstance(policy, dict) and isinstance(policy.get("allow"), list):
                allowed.update(str(h) for h in policy["allow"])
        where = f"{files[1]} networkPolicy.allow (or {files[0]})"
        missing = [h for h in GITHUB_HOSTS if h not in allowed and "*" not in allowed]
        if not missing:
            return {"status": "ok", "detail": "networkPolicy.allow names " + ", ".join(GITHUB_HOSTS), "where": where}
        return {"status": "blocked", "detail": "networkPolicy.allow lacks " + ", ".join(missing), "where": where}

    def static_permission_checks(self, home, workspace):
        """Cursor decides by `approvalMode` and the `permissions` lists of its CLI config."""
        user = home / ".cursor" / "cli-config.json"
        files = [user, workspace / ".cursor" / "cli.json"]
        configs = [(path, read_json(path)) for path in files]
        configs = [(path, data) for path, data in configs if data]
        needed = [f"Mcp({MCP_SERVER}:{tool})" for tool in MCP_READ_TOOLS]
        registered = mcp_registered([home / ".cursor" / "mcp.json", workspace / ".cursor" / "mcp.json"])
        if registered is False:
            return [Finding(self.name, "mcp_read", MISSING, "static",
                            f"the {MCP_SERVER} MCP server is not registered for Cursor",
                            setting=f"mcpServers.{MCP_SERVER}", file=str(home / ".cursor" / "mcp.json"),
                            fix="run: solar mcp install --clients cursor")]
        mode = next((d.get("approvalMode") for _, d in reversed(configs) if d.get("approvalMode")), None)
        wildcard = f"Mcp({MCP_SERVER}:*)"
        allow, deny = {}, {}
        for path, data in configs:
            perms = data.get("permissions")
            for entry in rule_list(perms, "allow"):
                allow.setdefault(entry, path)
            for entry in rule_list(perms, "deny"):
                deny.setdefault(entry, []).append(path)
        blocked = [e for e in [*needed, wildcard] if e in deny]
        if blocked:
            return [Finding(self.name, "mcp_read", MISSING, "static", f"denied: {', '.join(blocked)}",
                            setting="permissions.deny", file=", ".join(dict.fromkeys(str(f) for e in blocked for f in deny[e])),
                            fix="; ".join(f"remove {e} from permissions.deny in {', '.join(map(str, deny[e]))}" for e in blocked))]
        if mode != "allowlist":
            return [unknown(self.name, "mcp_read", f"approvalMode={mode or 'unset'} is not modelled; run the probe")]
        absent = [e for e in needed if e not in allow and wildcard not in allow]
        if absent:
            return [Finding(self.name, "mcp_read", MISSING, "static",
                            f"approvalMode=allowlist and permissions.allow lacks {', '.join(absent)}",
                            setting="permissions.allow", file=str(user),
                            fix=f"add {', '.join(absent)} to permissions.allow",
                            snippet=json.dumps({"permissions": {"allow": absent}}, indent=2))]
        if registered is None:
            return [unknown(self.name, "mcp_read",
                            "permissions.allow lists the Solar read tools, but no mcp.json could be read to confirm the server is registered")]
        return [Finding(self.name, "mcp_read", OK, "static", "permissions.allow lists the Solar read tools")]

    def stream(self, prompt: str, *, review=None, state_home=None):
        if review is not None:
            yield from self.stream_review(**review)
            return
        """Stream using --output-format stream-json."""
        self.log_prompt(prompt, " --output-format stream-json")
        self.last_usage = None
        new_key = "SOLAR_ROUTER_AGENT_CMD"
        old_key = "SOLAR_AI_AGENT_CMD"
        raw = (os.getenv(new_key) or os.getenv(old_key) or self.build_default_cmd()).strip()
        if "--output-format" not in raw:
            raw += " --output-format stream-json"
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
                if event_type == "assistant":
                    for block in event.get("message", {}).get("content", []):
                        if isinstance(block, dict) and block.get("type") == "text":
                            text = block.get("text", "")
                            if text:
                                full_text.append(text)
                                yield text
                elif event_type == "result":
                    usage = event.get("usage")
                    if isinstance(usage, dict):
                        self.last_usage = {
                            "input_tokens": usage.get("inputTokens", 0),
                            "output_tokens": usage.get("outputTokens", 0),
                            "cached_input_tokens": usage.get("cacheReadTokens", 0),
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
