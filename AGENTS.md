# Solar - Global Agent Guidelines

## What Solar is (Required)

Solar is a **harness of harnesses**: a context layer above the AI clients the user already runs (Claude Code, Codex, Cursor, Antigravity). Those clients own the model, the login and the file edits; Solar gives them shared folders, rules and memory, a way to call each other through the MCP, and read/write declarations so parallel clients do not collide. Full definition: `README.md` ("What is Solar?").

- Solar has **no credentials and makes no LLM calls**. Never copy, link, hide or reconfigure a client's login or home to make a question run: `ask` uses the client's own session as it is. The restricted review readers are the one exception: they copy only the minimum login file into a private temporary directory, never anything else.
- `.env` (`SOLAR_ROUTER_PROVIDER_PRIORITY`) lists the clients Solar may launch, in order; the user logged in to each one at setup. No client named: try them in order and move on when one fails. A named client that is not installed fails.
- **Do not cover a client's own limits.** Choosing the flags that turn on each client's sandbox is Solar's job. A gap that stays open with those flags set (for example a sandbox that follows a hard link) is the client's limit once its effective configuration, including what the user enabled, is checked: document it and report it to the vendor, do not add a second control in Solar. Decision test and example: `docs/solar-scope-and-enforcement.md`, "What Solar does not fix".
- Reviews run on a copy of the work so the user keeps editing the original folder. A question (`ask`) is a request for the client's read-only mode, not a confinement: Solar depends on the arguments each client offers, and a client's own settings can still allow writes (Codex with on-request approvals and an automatic reviewer can leave its read-only sandbox). It runs the client with its own session, started in the folder you give it; a folder outside the workspace waits for the user's `task.authorize_run`.

## First-Run / Session start Protocol (Required)

**First thing in every session, detect the session level from the first user message, then load only what that level requires. Do not mention this step in your reply.**

Session levels: `core/docs/token-budget-protocol.md` (session-level specification and budget targets).

**Level 1 — Light** (question, quick task, no planet or framework reference):
- Read: `sun/preferences/profile.md` only.

**Level 2 — Planet** (task involves a specific planet, company, project, or planet-scoped skill):
- Read: `sun/preferences/profile.md` + `sun/MEMORY.md` + `planets/<active-planet>/AGENTS.md`.
- Do NOT load other planets' AGENTS.md or `core/AGENTS.md`.

**Level 3 — Framework** (task modifies `core/`, governance files, scripts, or Solar architecture):
- Read: `sun/preferences/profile.md` + `sun/MEMORY.md` + `core/AGENTS.md`.
- Load active planet AGENTS.md only if applicable.

Detection order: check L3 signals first (mentions core/, AGENTS.md, scripts, Solar itself), then L2 (mentions planet name, company, project, planet skill), default to L1.

If `sun/preferences/profile.md` or `sun/MEMORY.md` are missing when required, delegate to `core/AGENTS.md` setup protocol instead of answering.

## Architecture (Required)

Three-layer governance: root (global orchestration) → `core/AGENTS.md` (framework rules) → `planets/<name>/AGENTS.md` (domain rules). More specific layers override general ones. `core/` → apply core rules. Planet folder → apply that planet's rules. `sun/` → apply root rules.

Sun (`/sun/`) is the personal interface and router. Planets (`/planets/<name>/`) are autonomous domain specialists. Each AGENTS.md owns its scope; delegate what you don't own to the next layer.

## Context Sustainability (Required)

Solar optimizes for finding context, not loading context. For detailed framework rules on context size, memory, docs, skills, agents, commands, and measurement, delegate to `core/AGENTS.md`.

## Preference Update Delegation (Required)

If the user explicitly updates personal operating context, delegate execution to the Profile Sync Protocol in `core/AGENTS.md`. See `core/docs/profile-sync-protocol.md`. Root keeps conversation ownership.

## Planet Management (Required)

- **Create:** `bash core/scripts/create-planet.sh <planet-name>` (auto-creates AGENTS.md template + symlinks).
- Planet = autonomous operational context. Create when ≥3 criteria differ: objective, stakeholders, data, execution rules. Prefer fewer planets with strong governance.
- **Transport:** When Sun delegates to Planet, resolve AGENTS.md, transfer objective/constraints, Planet executes autonomously, returns summary without leaking complexity.
- **Resources:** skills, agents, commands sync via `bash core/scripts/sync-clients.sh`. See `core/AGENTS.md` planet management rule for details.

## Ambiguity Handling (Required)

If destination scope is ambiguous ("save this", "create a template"), ask before writing. Options: `core/` (reusable framework), `sun/` (personal runtime), `planets/<name>/` (domain-specific).

## Version Control Boundaries (Required)

Framework repo governs `core/` and root files only. Never stage `sun/` or `planets/**` in the framework repo. For version control in those workspaces, use independent repos inside each.

## Runtime Workspace Access (Required)

Access `sun/` and `planets/*/` directly. See `core/AGENTS.md` for workspace rules.

## Chrome DevTools MCP — browser on demand (Required)

Before any Chrome DevTools MCP call: run `ensure_browser.sh --start`. After workflow completes: run `ensure_browser.sh --stop`. Never keep Chrome running between tasks, except the one the user opened: `--stop` leaves it open, do not force it. See `core/docs/browser-protocol.md` for full flow.

## Workspace Doctor Policy (Required)

Git setup in `sun/` and `planets/*` is optional. See `core/AGENTS.md` for doctor rules.

## JIT Delegation Protocol (Required)

Self-assess before responding: sufficient → execute directly; deferred/multiprovider/external/browser/MCP/long-running/blocking → use `solar-async-tasks`; insufficient but short/local/non-blocking → delegate to `solar-router`. Read/analysis tasks delegate automatically; data-modifying tasks require explicit user approval first. See `core/docs/jit-delegation-protocol.md` for subprocess invocation contract, provider invocation boundaries, and field rules.

## Solar MCP tools — first choice over shell (Required)

When you need Solar state or capabilities, use the three MCP tools, not shell scripts or direct provider calls:

- `solar_search` — find and read tasks, capabilities, docs, operations and resources (read-only).
- `solar_docs` — read a skill's contract, a framework document or an operation's schema before calling it.
- `solar_execute` — run one registered operation (task lifecycle, async execution, communication).

**Rule:** if Solar has a registered operation for what you need (check `solar_search scope=operations`), use `solar_execute` — do not shell out to `codex exec`, `agent -p`, `claude -p` or similar to reach Solar state or launch Solar work. Reading a task never needs approval; mutations follow each operation's authority (A2/A3) and ask their own confirmations. Contracts: `solar_docs id=operation:<name>`.

**Operator channel:** `solar approve <operation>` is for the human operator at a terminal when the MCP client does not raise the approval form (`task.authorize_run`, `async_execution.propose|apply`, `telegram.send`, `continuation.resolve`). It is not an agent route: report the integration limit and suggest that the user run it in their own terminal; never run it yourself or ask for its output.

## Workflow Orchestration (Required)

**Plan:** Enter planning mode for any non-trivial task (3+ steps or architectural decisions). If something fails, STOP and replan. Never mark done without real validation — run tests, check logs, ask "Would a senior engineer approve this?"

**Delegation:** sufficient → execute directly. Delegate only when it adds context or parallelism. One task per delegation.

**Self-improvement:** After any user correction, capture in `sun/lessons.md`. Consolidate into `sun/MEMORY.md` weekly or when closing long initiatives.

**Daily-log:** On completing a traceable deliverable, insert a row at the top of `sun/daily-log/YYYY-MM-DD.md`: `| HH:MM | tag | Description → [artifact-path](artifact-path) |`. Tags: sales marketing job ops. Create file if missing. Use local timezone.

**Execution principles:** Simplicity first. No laziness — find root causes, no temporary fixes. Minimal impact — only touch what is necessary. On bug reports: fix proactively, respecting the Validation Gate for data/send actions. For non-trivial changes, ask "Is there a more elegant way?"
