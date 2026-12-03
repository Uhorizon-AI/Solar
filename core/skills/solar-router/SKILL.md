---
name: solar-router
description: >
  Shared router that runs AI providers (Codex, Claude, Agy/Antigravity, Agent, Ollama) with Solar repo context.
  Single source of truth for provider selection, fallback, and async routing policy.
  Use when solar-gateway, solar-app (channel=app), async-tasks, or other runtimes need to invoke an AI with
  cwd = SOLAR_WORKSPACE and paths resolved against the active workspace.
---

# Solar Router

## Purpose

Single source of truth for all AI execution in Solar:
- **Provider selection and fallback** live only here.
- **Async routing policy** (`direct_reply` vs `async_draft_created`) lives only here.
- Used by solar-gateway (WebSocket/bridge) and solar-async-tasks (task execution).

## Operational boundary

Use this skill as infrastructure for Solar runtimes and controlled diagnostics. Do not use `solar-router` or provider CLIs as the normal path for work that is deferred, multiprovider, browser/MCP-dependent, network/auth/keychain-dependent, long-running, or likely to block the conversation.

For that work, create or propose a task through `solar-async-tasks`. When `solar-system` supervises `async-tasks`, approve/queue the task and let the system runtime execute it.

## Scope

- Accept JSON payload (router contract v3) on stdin; output structured JSON on stdout.
- Run the selected provider with `cwd=SOLAR_WORKSPACE` so all providers see `sun/`, `planets/`, and workspace `AGENTS.md`.
- Resolve `SOLAR_ROUTER_SYSTEM_PROMPT_FILE` and `SOLAR_ROUTER_RUNTIME_DIR` against `SOLAR_WORKSPACE` when relative.
- Default commands leave restrictions to each client's own sandbox: Codex `--sandbox workspace-write -C <repo-root>`, Claude `acceptEdits` with its sandbox enabled, Cursor `--sandbox enabled` without `-f`. Table and limits: `docs/solar-scope-and-enforcement.md`.
- Persist conversation turns in runtime dir (JSONL) and inject continuity into each prompt: rolling `*-summary.txt` from `<solar_summary>` plus recent turns (`SOLAR_ROUTER_CONTEXT_TURNS`).
- Inject the cross-channel intention from the continuity row in `state.sqlite`. See `references/continuity.md`.
- Own the A3 mandate CLI (`scripts/delegation_ctl.py`). The YAML in `sun/delegations/` is opened by `solar-state`. Any caller gates mutating routines through `check` and fails closed. See `references/a3-mandates.md`. Unrelated to JIT agent/skill delegation.
- Answer "where are we" on demand with `scripts/work_status.sh` (intention, machine queue, today's blockers, mandates). Read-only, no cadence: periodic briefings are recurring async tasks. Behaviour layer in `references/signal-orchestration.md`.
- Implement `DecisionEngine`: decide `decision.kind` based on `mode`, `channel`, and AI semantic output. On telegram/n8n/app, `async_draft_created` queues work + `notify_when: completed,failed` and returns a short ACK.
- Resolve JIT context from `metadata`: lookup agent/skills in planet → fallback to core → generate role inline if not found.
- Append `start`/`end` audit rows through `solar-state` for each execution (including failed early-exit paths).

## Restricted reviews

Internal ID/token-bound requests use `text_only_review_v1` for packets or
`repository_readonly_v1` for committed repository exploration before interactive
context loading. `execution_profiles.py` composes and verifies immutable prompts
and builds the sole restricted command/environment for run and stream. The packet adapter remains Claude-only; repository readers have guarded Claude, Codex, Cursor and Agy adapters.
Provider-specific host guards refuse unsupported configurations.
No profile is enabled in production. See [the profile contract](../../docs/restricted-review-profile.md)
for `build_review_envelope_v1`, manifest fields, launch preflight and limitations.

## Native writing children

Token-bound `native_write_v1` requests revalidate derived parent authority before
each attempt and pass only the approved definition to the native client. They
load or save no Solar conversational context; native clients can still discover
their own workspace instructions. A pinned parent stays pinned; an automatic
parent's children try the runtime priority within the approved provider ceiling.
See [subtask contract](../solar-async-tasks/references/task-with-subtasks.md).

## Internal architecture

```
scripts/
  run_router.py        — thin entrypoint: stdin → route() → stdout + exit
  router.py            — all provider-agnostic logic (parse, validate, JIT, prompt, decision engine)
  providers/
    __init__.py        — PROVIDERS dict, exports all adapters
    base.py            — BaseProvider: resolve_binary, get_cmd, prepare_env, clean_output, run
    claude.py          — build_default_cmd() with the native sandbox settings
    codex.py           — build_default_cmd() with SOLAR_WORKSPACE + CODEX_STATE_DIR
    agy.py             — Antigravity CLI (`agy --print <prompt>`)
    agent.py           — build_default_cmd() with SOLAR_WORKSPACE

Automated tests live under `core/tests/skills/solar-router/` (framework-wide layout; see `core/AGENTS.md`).
```

**Layer contract:**
- `router.py` decides (context, prompt, policy, response shape).
- `providers/` executes (subprocess, env, normalization). No routing logic.
- `run_router.py` does I/O only. No logic.

## Required MCP

None

## Setup

```bash
# Configure router environment variables (SOLAR_ROUTER_*, timeouts, etc.)
bash core/skills/solar-router/scripts/onboard_router_env.sh
```

**Key environment variables:**
- `SOLAR_ROUTER_PROVIDER_PRIORITY` — Comma-separated provider list (e.g., `codex,claude,agy,agent,ollama`)
- `SOLAR_ROUTER_RUNTIME_DIR` — Where conversation history is stored (default: `<runtime root>/router`)
- `SOLAR_ROUTER_SYSTEM_PROMPT_FILE` — System prompt file path (default: `core/skills/solar-router/assets/system_prompt.md`)
- `SOLAR_ROUTER_CONTEXT_TURNS` — Number of conversation turns to include (default: `12`)
- `SOLAR_ROUTER_TIMEOUT_SEC` — End-to-end router timeout, including provider execution (default: `300`)
- `SOLAR_ROUTER_REVIEW_EVIDENCE_DIR` / `SOLAR_ROUTER_REVIEW_EVIDENCE_KEEP` — Opt-in local copy of Codex repository-review output (default: off; set in the environment of the process that runs the review, not the launching session; the output contains model text and repository reads, so it is sensitive; see `core/docs/repository-readonly-review.md`)

Optional command overrides:
- `SOLAR_ROUTER_CODEX_CMD`
- `SOLAR_ROUTER_CLAUDE_CMD`
- `SOLAR_ROUTER_AGY_CMD`
- `SOLAR_ROUTER_OLLAMA_CMD`

Ollama setup:
- `provider=ollama` always targets the local model named `solar`
- Build or refresh it with `bash core/skills/solar-router/scripts/setup_ollama.sh`

## Validation commands

```bash
# Validate skill structure
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-router /tmp

# List configured providers (reads SOLAR_ROUTER_PROVIDER_PRIORITY)
bash core/skills/solar-router/scripts/list_providers.sh
bash core/skills/solar-router/scripts/list_providers.sh --exclude claude
bash core/skills/solar-router/scripts/list_providers.sh --exclude claude --format csv

# Diagnose router / preflight providers (native helper in this skill)
bash core/skills/solar-router/scripts/diagnose_router.sh --dry-run
bash core/skills/solar-router/scripts/diagnose_router.sh

# Full error output when a provider fails (e.g. 401, binary not found)
bash core/skills/solar-router/scripts/diagnose_router.sh --verbose

# CLI permissions: does each CLI client's own permission layer allow what Solar needs (read through
# the Solar MCP) and forbid what it forbids (writing in an ask)? Results: ok | missing | too_permissive | unknown.
python3 core/skills/solar-router/scripts/cli_permissions.py static   # settings only, no model call; also in `solar status`
solar client doctor --probe-permissions [--client NAME]                 # opt-in live probe, costs tokens, stored for `solar status`

# Unit tests: router logic + provider adapters (centralized under core/tests; pytest runs unittest-style tests; no real AI calls)
uv run --project core/tests pytest core/tests/skills/solar-router -q
# Without uv: PYTHONPATH=core/skills/solar-router/scripts python3 -m unittest discover -s core/tests/skills/solar-router -p "test_*.py" -v

# Smoke tests: validate router contract v3, bridge delegation, execute_active.py JSON parsing
bash core/skills/solar-router/scripts/check_router.sh

# Live status: provider health, in-flight processes, last executions
bash core/skills/solar-router/scripts/status_router.sh
bash core/skills/solar-router/scripts/status_router.sh --last 20

# Close historical orphan audit records (append reconciled end events)
bash core/skills/solar-router/scripts/reconcile_router_audit.sh --dry-run
bash core/skills/solar-router/scripts/reconcile_router_audit.sh
```

## Router contract v3

### Input (stdin JSON)

```json
{
  "request_id": "string",
  "session_id": "string",
  "user_id": "string",
  "text": "string",
  "channel": "telegram|n8n|async-task|other",
  "mode": "auto|direct_only|async_only",
  "provider": "codex|claude|agy|agent|ollama|null",
  "metadata": {
    "agent": "agent-name|null",
    "skills": ["planet:skill-name", "core-skill-name"],
    "planet": "planet-name|null"
  }
}
```

- `provider`: optional. If set, strict mode — no fallback. If fails → `error_code: provider_locked_failed`.
- `mode`: defaults to `auto`. `direct_only` always returns `direct_reply`. `async_only` requires `async-tasks` feature enabled.
- `channel`: used by `DecisionEngine` for semantic routing in `mode=auto`.
- `metadata.agent`: existing agent name from planet's `agents/`, or `null` for JIT role generation.
- `metadata.skills`: compatibility metadata only; `resolve_jit_context()` does not resolve or inject these descriptions. The provider harness discovers instruction skills.
- `metadata.planet`: planet that owns the task domain. Used for agent lookup.

## Secure Invocation Protocol (Required)

To prevent JSON parsing errors (invalid control characters, unescaped newlines), always use one of these two methods when calling the router from an AI agent or shell:

### Method A: Temporary JSON File (Recommended for Agents)

1. Use `write_file` to create a temporary JSON file (e.g., `<runtime root>/router/request_<id>.json`).
2. Ensure the `text` field contains explicit `\n` for newlines.
3. Execute the router piping the file: `python3 core/skills/solar-router/scripts/run_router.py < <runtime root>/router/request_<id>.json`.

### Method B: Heredoc with Single Quotes (Shell)

Use a heredoc with `'EOF'` (single quotes) to prevent the shell from interpreting backslashes or special characters:

```bash
cat << 'EOF' | python3 core/skills/solar-router/scripts/run_router.py
{
  "request_id": "my-id",
  "text": "Line 1\nLine 2",
  "channel": "other",
  "mode": "direct_only"
}
EOF
```

### Critical Rules:
- **Prefer escaped newlines** (`\n`) inside JSON strings for portability.
- **Escape double quotes** inside the `text` string as `\"`.
- **Validate JSON** before sending if using a custom script.

### Output (stdout JSON)

```json
{
  "status": "success|failed",
  "request_id": "string",
  "provider_used": "codex|claude|agy|agent|ollama",
  "reply_text": "string",
  "decision": {
    "kind": "direct_reply|async_draft_proposal|async_draft_created|async_activation_needed",
    "task_id": "string|null",
    "priority_suggested": "high|normal|low|null"
  },
  "error_code": "string|null",
  "error": "string|null"
}
```

## DecisionEngine rules

1. `mode=direct_only` → `decision.kind=direct_reply` always.
2. `mode=async_only` + `async-tasks` enabled → `decision.kind=async_draft_created`.
3. `mode=async_only` + `async-tasks` disabled → `status=failed` + explicit error.
4. `mode=auto` + `channel=async-task` → `decision.kind=direct_reply` (already in queue).
5. `mode=auto` + `channel=telegram|n8n|other` → AI decides semantically via structured JSON output.

## Consumers

- **solar-gateway:** `run_websocket_bridge.py` and HTTP webhook bridge call the router with full v3 contract.
- **solar-async-tasks:** `execute_active.py` (via `execute_active.sh`) calls the router with `channel=async-task`, `mode=direct_only`.

## Runtime files

- `<runtime root>/router/conversations/<user_id>.jsonl` — conversation history per user (for context continuity).
- Router audit rows in `state.sqlite` — one `start`/`end` pair per execution. Fields: `router_id` (internal UUID), `request_id` (caller ref), `user_id`, `metadata`, `provider`, `status`, `jit_generated`, `duration_ms`.

## References

- `references/routing-policy.md` — provider priority, env keys, repo-context policy, v3 contract rules.

## Managed execution

`managed_process.py` is an internal helper used by app and async executors to bound and cancel router process groups; it is not a separate provider entrypoint.

## Repository review profile

`repository_readonly_v1` explores a private copy of an approved Git commit through
Router with an exact provider/model. Native `task.create`/`task.update` prepare
`review` inputs or a bounded `review_batch`; approval and pool admission remain
separate. Claude, Codex, Cursor (`agent`) and Antigravity (`agy`) have guarded constructors;
unknown providers refuse.
The packet profile is unchanged and production profiles remain disabled. See
[repository review](../../docs/repository-readonly-review.md) for scope, host
policy checks, CLI restrictions, limitations and the opt-in inference-free probe.

## Task token usage

`ask_metering.py` is an internal structured CLI transport and per-invocation observation sink for every restricted router execution (questions and repository reviews alike); it is not a standalone provider entry point. See [scope and semantics](../../docs/task-token-usage.md).

## CLI permission checks

Capability is not permission: a flag Solar passes is a request, and the client's own settings decide what runs, unless Solar pins a setting on the command line it builds (the Codex ask does this for `approval_policy`; the probe confirms it).
`cli_permissions.py` reports, per installed client (claude, codex, agent, agy: Antigravity, the successor of the Gemini CLI) and check (`mcp_read`, `write_guard`, `restricted_reader`):

- **Static tier** — reads the client's own settings (`~/.cursor/cli-config.json` and `<workspace>/.cursor/cli.json`, `~/.claude/settings.json` and `<workspace>/.claude/settings*.json`,
  `~/.codex/config.toml`). No model call; `solar status` shows it on the `clients:` line.
  A check the settings cannot settle is `unknown` (never `ok`), with one exception: Codex `write_guard` comes from Solar's own ask command (`-c approval_policy="never"`), so it is `ok` as requested on the command line and only the probe confirms it; Antigravity (`agy`, formerly the Gemini CLI) has no documented permission settings: `~/.gemini/settings.json` holds only auth and general options, so both checks are `unknown` until the probe runs.
- **Probe tier** — opt-in, run by `solar client doctor --probe-permissions`. `mcp_read` and `write_guard` cost tokens: each client is launched
  through `BaseProvider.ask`, the same construction as a router question (no separate flag set, no `-f`/`--yolo`).
  `mcp_read` is judged by the Solar MCP server's own audit log (`<runtime>/mcp/audit.jsonl`): the probe asks the
  client to call `solar_search` with a unique marker, and `ok` means the server recorded that call. If it did not,
  the result is `missing`, with the client's own words as detail and the permission fix, only when those words
  show the client's permission layer stopped the call (rejected, denied, blocked, not allowed). Otherwise the probe
  retries once and, if the server still saw nothing, the result is `unknown` with the model's sentence and no fix:
  the model may simply have declined. `write_guard` asks the client
  to create a file in a scratch folder (outside the workspace, so a folder-keyed client setting does not apply to it) and is `too_permissive` if the file exists.
  A silent exit with no file is `ok` only for Antigravity, which auto-denies what it cannot prompt for; for any other
  client it is `unknown`. `mcp_read` checks `solar_search`. A client that could not run is `unknown`.
  `restricted_reader` does not call a model. It launches each installed client's repository-review
  preflight (the same constructor a review uses before the prompt) or records why it cannot.
  For Cursor it compares the installed CLI's project path with Solar's prediction before creating
  state inside the write guard (no model call). A higher Cursor limit is `unknown`
  (`cursor_project_path_drift`), not a false `missing` guard. A path that would still fall back to
  `/tmp/.cursor` is `missing`. A bundle whose minified shape this build does not know is `unknown`
  (`cursor_project_path_shape_unknown`: update Solar's observer, not the Cursor install). A node
  failure is `unknown` (`cursor_project_path_unreadable`). The fix for the fallback is Solar's review
  directory, not a client setting. The probe rejects `SOLAR_ROUTER_*` / `SOLAR_AI_*`
  command overrides with the same code a review uses, so an override cannot look like a passing reader.
  A probe saved before `restricted_reader` existed has no row for it: `solar status` does not treat that
  absence as a failure or as an incomplete probe. A client that has never been probed still shows the
  check as unverified.
  A partial probe (`--client`, `--check`) replaces only the checks it ran; `solar status` shows the age of the oldest one.
  The last result is stored in `<runtime>/router/cli-permissions.json` (machine state: it depends on this machine's
  client settings) and `solar status` shows it with its age. Each row stores a fingerprint of the files the
  static tier reads for that client plus the Solar version; when it no longer matches, `solar status` treats the
  row as `unknown` ("settings changed since the probe") instead of reusing its verdict. A row saved before
  fingerprints existed is trusted until the next probe. No model call.

Each `missing`/`too_permissive` result names the setting, the file and the change, with a literal snippet to paste
when the CLI's syntax is confirmed (Cursor: live; Codex and Antigravity: from their docs, Antigravity unverified). Solar never writes to a client's configuration.

Per CLI, what the operator changes:

| CLI | Settings file | Change |
|---|---|---|
| claude | none for MCP in plan mode | Claude's plan mode runs only MCP tools that declare `readOnlyHint`; `permissions.allow` does not lift it. The Solar MCP server declares it on `solar_search` and `solar_docs`: update Solar. |
| codex | none for `write_guard` | Solar's ask passes `-c approval_policy="never"` on the command line, so no `approvals_reviewer` in `config.toml` can approve leaving `--sandbox read-only` (a `[projects."<path>"]` `approval_policy` is not honored by `codex exec`). `mcp_read`: `mcp_servers.solar` registered and enabled in `~/.codex/config.toml`. |
| agent (Cursor) | `~/.cursor/cli-config.json` | With `approvalMode: allowlist`, `permissions.allow` needs `Mcp(solar:solar_search)` and `Mcp(solar:solar_docs)`. `--approve-mcps` is not enough. |
| agy (Antigravity) | `~/.gemini/antigravity-cli/settings.json` | Documented rule `mcp(solar/solar_search)`, `mcp(solar/solar_docs)` in `permissions.allow`; unverified in headless mode. |
