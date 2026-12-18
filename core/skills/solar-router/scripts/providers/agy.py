import json
import os
import re
import shlex

from cli_permissions import Finding, MCP_READ_TOOLS, MCP_SERVER, UNKNOWN
from .base import BaseProvider, SOLAR_WORKSPACE

# Antigravity treats -p/--print/--prompt as options that take the prompt as their
# value (unlike Claude/Cursor, where -p is a bare non-interactive switch).
_PRINT_FLAGS = frozenset({"-p", "--print", "--prompt"})


GH_TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
GH_CONFIG_DIR_VAR = "SOLAR_ROUTER_GH_CONFIG_DIR"


def gh_config_dir():
    """The `gh` config directory the user chose (SOLAR_ROUTER_GH_CONFIG_DIR), or None.

    Opt-in, and used today only for Antigravity: Codex and Cursor keep their own login and Claude its
    excluded commands, so tasks that write keep working. Solar only passes the path: it never opens `hosts.yml`, never copies or moves the token
    and never puts it in an environment. Antigravity's sandbox hides the keychain where `gh` keeps
    its login, so the user keeps a dedicated, read-only token in a directory of their own choice.
    A relative path, a missing directory or a directory without `hosts.yml` is ignored.
    """
    raw = (os.getenv(GH_CONFIG_DIR_VAR) or "").strip()
    if not raw:
        return None
    path = os.path.expanduser(raw)
    if not os.path.isabs(path) or not os.path.isfile(os.path.join(path, "hosts.yml")):
        return None
    return path


def native_sandbox_settings() -> dict:
    """Session-only settings for a task: commands run only inside Antigravity's own sandbox.

    `proceed-in-sandbox` runs a command automatically when it is sandboxed and needs approval to
    leave it; headless mode cannot approve, so leaving the sandbox is refused. A blanket
    `command(*)` allow rule is not used: Antigravity documents it as allowing a command inside or
    outside the sandbox. The Solar MCP read tools are named one by one.
    """
    allow = [f"mcp({MCP_SERVER}/{tool})" for tool in MCP_READ_TOOLS]
    gh_dir = gh_config_dir()
    if gh_dir:
        # Network to GitHub only, and read access to that one directory (measured: with both and
        # GH_CONFIG_DIR, `gh` works inside the sandbox; without a token there it answers 401).
        allow += ["read_url(github.com)", f"read_file({gh_dir})"]
    return {
        "toolPermission": "proceed-in-sandbox",
        "permissions": {"allow": allow},
    }


class AgyProvider(BaseProvider):
    """Antigravity CLI provider (`agy`).

    Command override: ``SOLAR_ROUTER_AGY_CMD``. Legacy ``*_GEMINI_CMD`` is not
    read — rename it; ``solar client doctor`` / ``upgrade`` warn if present.
    """

    name = "agy"
    # Antigravity is the successor of the Gemini CLI. Its ~/.gemini/settings.json carries no
    # permission rules, so static_permission_checks stays the base default (unknown).
    last_usage: dict | None = None

    def build_default_cmd(self) -> str:
        # agy --help: --print takes the prompt as its value. Keep -p/--print out of
        # this template; get_cmd always appends --print <prompt> last so other flags
        # are never eaten as the prompt (see issue from measure-110: `-p took
        # "--dangerously-skip-permissions" as its prompt`).
        # `--sandbox` confines the shell; with `--mode accept-edits` the edit tool still needs a
        # `write_file` permission outside the workspace, which headless mode cannot give. No
        # `--dangerously-skip-permissions`: it approved everything (measured: writes in $HOME,
        # network). SOLAR_ROUTER_AGY_CMD can still replace the whole command.
        settings = shlex.quote(json.dumps(native_sandbox_settings(), separators=(",", ":")))
        return f"agy --sandbox --mode accept-edits --settings {settings} --add-dir {shlex.quote(str(SOLAR_WORKSPACE))}"

    def prepare_env(self, base_env):
        env = super().prepare_env(base_env)
        gh_dir = gh_config_dir()
        if gh_dir:
            # gh gives these variables priority over hosts.yml: an inherited write token would
            # silently replace the read-only one the user set up for this client.
            for name in GH_TOKEN_VARS:
                env.pop(name, None)
            env["GH_CONFIG_DIR"] = gh_dir
        return env

    def get_cmd(self, prompt: str, state_home=None) -> list:
        """Build argv with the prompt bound to --print, never as a bare trailing arg.

        Strips any bare or ``=``-form -p/--print/--prompt from the env/default
        template (including a misplaced ``agy -p --sandbox…``)
        and reattaches ``--print`` immediately before the real prompt.
        """
        new_key = f"SOLAR_ROUTER_{self.name.upper()}_CMD"
        old_key = f"SOLAR_AI_{self.name.upper()}_CMD"
        raw = (os.getenv(new_key) or os.getenv(old_key) or self.build_default_cmd()).strip()
        parts = shlex.split(raw)
        if not parts:
            raise RuntimeError(f"{new_key} is empty")
        out = [self.resolve_binary(parts[0])]
        i = 1
        while i < len(parts):
            tok = parts[i]
            if tok in _PRINT_FLAGS:
                i += 1
                if i < len(parts) and not parts[i].startswith("-"):
                    i += 1
                continue
            if tok.startswith(("-p=", "--print=", "--prompt=")):
                i += 1
                continue
            out.append(tok)
            i += 1
        return self.assemble(out, prompt, ["--print", prompt], state_home=state_home)

    def ask_separator(self):
        # The prompt is the value of --print, so it can never be read as an option.
        return ["--print"]

    def read_only_args(self, cwd):
        return ["--mode", "plan", "--add-dir", str(cwd)], "--mode plan"

    def static_network_check(self, home, workspace):
        """`--sandbox` has no network and hides the keychain: `gh` needs a dedicated config dir (opt-in)."""
        if os.getenv("SOLAR_ROUTER_AGY_CMD") or os.getenv("SOLAR_AI_AGY_CMD"):
            return {"status": "unknown", "detail": "the launch command is overridden; Solar does not know its sandbox", "where": "SOLAR_ROUTER_AGY_CMD"}
        if gh_config_dir():
            return {"status": "ok", "detail": f"{GH_CONFIG_DIR_VAR} points to a gh config dir (read_url + read_file + GH_CONFIG_DIR); configuration found, token not opened or tested",
                    "where": GH_CONFIG_DIR_VAR}
        if (os.getenv(GH_CONFIG_DIR_VAR) or "").strip():
            return {"status": "blocked", "detail": f"{GH_CONFIG_DIR_VAR} is set but ignored: it must be an absolute path to a directory that holds hosts.yml",
                    "where": GH_CONFIG_DIR_VAR}
        return {"status": "blocked", "detail": "no network and no keychain for gh; set a gh config dir with a read-only token",
                "where": f"{GH_CONFIG_DIR_VAR} in .env (absolute path to a dir with hosts.yml), or route GitHub tasks to another client"}

    def static_permission_checks(self, home, workspace):
        """No readable rules to judge, so `unknown`; the fix is what Antigravity's docs give.

        The `mcp(server/tool)` syntax comes from its permissions documentation and is not verified
        here (a third-party report says headless mode may ignore allow rules): the probe decides.
        """
        rules = [f"mcp({MCP_SERVER}/{tool})" for tool in MCP_READ_TOOLS]
        return [Finding(self.name, "mcp_read", UNKNOWN, "static",
                        "no readable permission rules; if the probe reports it blocked, the documented rule is below (unverified)",
                        setting="permissions.allow", file=str(home / ".gemini" / "antigravity-cli" / "settings.json"),
                        fix=f"add {', '.join(rules)} to permissions.allow",
                        snippet=json.dumps({"permissions": {"allow": rules}}, indent=2))]

    def clean_output(self, output: str) -> str:
        cleaned = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", output)
        if (
            "Please visit the following URL to authorize the application" in cleaned
            or "Enter the authorization code:" in cleaned
        ):
            raise RuntimeError(
                "agy returned OAuth prompt in headless mode; "
                "run `agy auth login` (or equivalent) for non-interactive use"
            )
        if "Individual quota reached" in cleaned:
            raise RuntimeError(cleaned.strip())
        return cleaned
