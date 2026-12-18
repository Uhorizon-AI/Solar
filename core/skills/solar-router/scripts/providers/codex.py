import importlib.util
import json
import os
import pathlib
import shlex
import subprocess
import sys

from cli_permissions import Finding, MCP_SERVER, MISSING, OK, read_toml, unknown
from .base import BaseProvider, SOLAR_WORKSPACE, env_int


WRITE_GUARD_OVERRIDE = 'approval_policy="never"'


class CodexProvider(BaseProvider):
    name = "codex"
    last_usage: dict | None = None

    def build_default_cmd(self) -> str:
        # Codex dropped --full-auto; current CLIs take --sandbox instead.
        # `-c approval_policy="never"` stops an automatic `approvals_reviewer` in the user's config
        # from approving a write outside the sandbox (measured: the patch tool wrote in $HOME).
        # Exotic installs can override the whole command with SOLAR_ROUTER_CODEX_CMD.
        return (
            "codex exec --skip-git-repo-check --sandbox workspace-write "
            f"-c {shlex.quote(WRITE_GUARD_OVERRIDE)} -C {shlex.quote(str(SOLAR_WORKSPACE))} --"
        )

    def ask_prefix(self):
        return ["exec", "--skip-git-repo-check"]

    def read_only_args(self, cwd):
        # `approval_policy="never"` closes the way out of the read-only sandbox: with an automatic
        # `approvals_reviewer` in the user's config, Codex asks for elevated execution and the
        # reviewer grants it. A `[projects."<path>"]` override of the policy is not honored by
        # `codex exec`, so only a command-line `-c` is reliable; it wins over config.toml.
        return ["--sandbox", "read-only", "-c", WRITE_GUARD_OVERRIDE, "-C", str(cwd)], "--sandbox read-only"

    def permission_fix_hint(self, check: str) -> str:
        if check == "write_guard":
            return (f"update Codex and check that it accepts `-c {WRITE_GUARD_OVERRIDE}` on `codex exec`; "
                    "Solar passes it on every ask, so config.toml settings do not apply")
        return super().permission_fix_hint(check)

    def ask_separator(self):
        return ["--"]

    def static_network_check(self, home, workspace):
        """Codex's workspace-write network is all or nothing: `[sandbox_workspace_write] network_access`.

        Solar passes `approval_policy="never"`, so nobody can approve an escalation at run time:
        the setting has to be on before the task starts.
        """
        if os.getenv("SOLAR_ROUTER_CODEX_CMD") or os.getenv("SOLAR_AI_CODEX_CMD"):
            return {"status": "unknown", "detail": "the launch command is overridden; Solar does not know its sandbox", "where": "SOLAR_ROUTER_CODEX_CMD"}
        path = pathlib.Path(os.getenv("CODEX_HOME") or home / ".codex") / "config.toml"
        where = f"{path} [sandbox_workspace_write] network_access"
        config = read_toml(path)
        if config is None:
            return {"status": "unknown", "detail": f"{path} is missing or unreadable", "where": where}
        section = config.get("sandbox_workspace_write")
        if isinstance(section, dict) and section.get("network_access") is True:
            return {"status": "ok", "detail": "network_access = true (all hosts: Codex cannot filter by domain)", "where": where}
        return {"status": "blocked", "detail": "network_access is not true: the shell has no network and an escalation is refused", "where": where}

    def static_permission_checks(self, home, workspace):
        """`write_guard` comes from Solar's own ask command; `mcp_read` from `mcp_servers` in config.toml."""
        flags, _ = self.read_only_args(workspace)
        if WRITE_GUARD_OVERRIDE in flags:
            write = Finding(self.name, "write_guard", OK, "static",
                            f"the ask command passes -c {WRITE_GUARD_OVERRIDE}, which config.toml cannot override (requested, not verified: the probe confirms)")
        else:
            write = unknown(self.name, "write_guard", "the ask command does not pin the approval policy; run the probe")
        codex_home = pathlib.Path(os.getenv("CODEX_HOME") or home / ".codex")
        path = codex_home / "config.toml"
        config = read_toml(path)
        if config is None:
            why = ("needs Python 3.11+ (tomllib) to read it" if importlib.util.find_spec("tomllib") is None
                   else "is missing or unreadable")
            return [unknown(self.name, "mcp_read", f"{path} {why}"), write]
        servers = config.get("mcp_servers")
        servers = servers if isinstance(servers, dict) else {}
        if MCP_SERVER not in servers:
            read = Finding(self.name, "mcp_read", MISSING, "static", f"the {MCP_SERVER} MCP server is not registered for Codex",
                           setting=f"mcp_servers.{MCP_SERVER}", file=str(path), fix="run: solar mcp install --clients codex")
        elif isinstance(servers[MCP_SERVER], dict) and servers[MCP_SERVER].get("enabled") is False:
            read = Finding(self.name, "mcp_read", MISSING, "static", f"mcp_servers.{MCP_SERVER} is disabled",
                           setting=f"mcp_servers.{MCP_SERVER}.enabled", file=str(path), fix="set enabled = true")
        else:
            read = unknown(self.name, "mcp_read", "registered; only the probe shows whether a read call is approved")
        return [read, write]

    def stream(self, prompt: str, *, review=None, state_home=None):
        if review is not None:
            yield from self.stream_review(**review)
            return
        self.log_prompt(prompt, " --json")
        self.last_usage = None
        new_key = "SOLAR_ROUTER_CODEX_CMD"
        old_key = "SOLAR_AI_CODEX_CMD"
        raw = (os.getenv(new_key) or os.getenv(old_key) or self.build_default_cmd()).strip()
        parts = shlex.split(raw)
        parts[0] = self.resolve_binary(parts[0])

        # Insert --json before -- separator if present, otherwise append it
        if "--" in parts:
            sep_idx = parts.index("--")
            parts.insert(sep_idx, "--json")
        else:
            parts.append("--json")

        cmd = self.assemble(parts, prompt, state_home=state_home)
        env = self.prepare_env(os.environ.copy())
        timeout_sec = env_int("SOLAR_ROUTER_TIMEOUT_SEC", 300)
        debug = os.getenv("SOLAR_ROUTER_CODEX_DEBUG_EVENTS", "").strip() == "1"

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=self.get_cwd(),
            env=env,
        )

        deltas: list[str] = []
        last_item_message: str | None = None
        fallback_result: str | None = None
        logged_unknown: set[str] = set()

        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue

                event_type = event.get("type", "")

                if event_type == "agent_message.delta":
                    delta = event.get("delta", "")
                    if delta:
                        deltas.append(delta)
                        yield delta
                elif event_type == "item.completed":
                    item = event.get("item", {})
                    if item.get("type") == "agent_message":
                        text = item.get("text", "")
                        if text:
                            last_item_message = text
                elif event_type == "turn.completed":
                    usage = event.get("usage")
                    if isinstance(usage, dict):
                        self.last_usage = {
                            "input_tokens": usage.get("input_tokens", 0),
                            "output_tokens": usage.get("output_tokens", 0),
                            "cached_input_tokens": usage.get("cached_input_tokens", 0),
                        }
                    if not deltas:
                        result = event.get("result", "")
                        if result:
                            fallback_result = result
                else:
                    if debug and event_type not in logged_unknown:
                        print(f"[solar-router][codex] unknown event: {event_type}", file=sys.stderr)
                        logged_unknown.add(event_type)

            proc.wait(timeout=timeout_sec)

            if not deltas:
                if last_item_message:
                    yield last_item_message
                elif fallback_result:
                    yield fallback_result

            if proc.returncode != 0:
                stderr = proc.stderr.read().strip()  # type: ignore[union-attr]
                raise RuntimeError(stderr or "provider returned non-zero")
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError("provider timed out")
