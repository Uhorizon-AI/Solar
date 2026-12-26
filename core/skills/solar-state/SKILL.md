---
name: solar-state
description: >
  What is in the runtime state: tasks, the router audit, cross-channel
  continuity and the events of A3 mandates, in one SQLite base that only this
  skill opens. `solar-paths` says where; this says what. Use when a component
  needs to read or change shared runtime state — never by opening the files or
  the base directly.
---

# Solar State

`solar-paths` answers **where** runtime state lives. This skill answers **what
is there**, and is the only thing that reads or writes the state more than one
component uses.

**Status: the shared runtime is one sqlite base.** Tasks, the router audit,
cross-channel continuity and A3 mandate events are read and written only
through this skill. A runtime whose format is not `sqlite` is refused.
`solar client update` and `solar client sync` call `migrate`; `rollback` is
the way back. The base belongs to one workspace (`workspace-owner.json`).
`session` reads that workspace's id from `$SOLAR_WORKSPACE/.solar/settings.json`.

## Required MCP

None

## What lives here

| In the base | What it is |
|---|---|
| `tasks` | One row per async task: status, the frontmatter as an ordered list, the body |
| `transitions` | Every allowed status move. A move not in the table fails |
| `task_links`, `task_events` | Parent–child relations; every status change, with who made it |
| `audit` | The router audit, one JSON line per row, verbatim |
| `continuity` | The cross-channel intention, one JSON document |
| `delegation_events`, `delegation_streams` | The `events` and `shadow` streams of each A3 mandate; a stream exists even when empty |
| `subtask_plans` | The children a parent declared, JSON verbatim |
| `cancellation_requests` | Pending cancellation requests |
| `async_policy` | The applied execution configuration: capacity (initially 1), provider limits, exclusive wait. Every claim reads it |
| `execution_reservations`, `reservation_scopes`, `reservation_resources` | One place per running or ending execution: its token, lease, owner process, scopes and resources |
| `execution_lifecycle`, `execution_groups`, `execution_cleanup_holds` | Captured executor/command groups, ending markers and durable cleanup exclusions; reservations stay held until groups are proved gone |
| `task_authorizations`, `claim_waits` | Provenance of a derived (subtask) authorization; the clock of an exclusive task that waits to start |

Taking a place and becoming `active` are one transaction, with the same rules for every entry
point, and completing, releasing or failing an active task needs its execution token. Contract:
`core/docs/execution-reservations.md`.

Not here, on purpose: the mandates themselves (YAML that Louis writes in
`sun/delegations/`), execution logs (files; a task keeps the path), and state
only one component reads (router conversations, `gateway/`, `host/`, `mcp/`).

## How to use it

Python:

```python
_STATE_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "solar-state" / "scripts"
if str(_STATE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_STATE_SCRIPTS))

import solar_state  # noqa: E402

with solar_state.session() as state:
    task_id = state.task_create([("title", '"Review the plan"'), ("priority", "normal")],
                                body="# Review the plan\n", status="queued")
    if state.task_claim(task_id, worker="worker-1"):
        ...

with solar_state.read_session() as state:
    state.task_get(task_id)   # shared lock, no daily backup, creates nothing
```

`read_session()` opens the existing `state.lock` shared and holds it for the
whole read. It does not create the lock, the database, or the daily backup.
It refuses when the lock, the owner, the format, or the schema is missing.
Writers keep using `session()`.

`agent_continuity(planet, agent, responsibility, task_id)` reads an explicitly
selected task checkpoint, refusing mismatched identity or workspace ownership.
It does not select a newest task, confirm a previous effect or authorize retry.
Portable continuity is incorporated through `continuity_update` in the existing
document's `portable_agents` map; no extra shared schema or task activation.

Bringing existing state in, verbatim (for the cutover):

```python
state.task_import(document_text, status="queued")   # the pairs, untouched
state.audit_import_line(line)                        # the JSON line as written
state.delegation_event_import_line(mandate, "events", line)
state.continuity_import_text(text)
```

and back out: `task_export`, `audit_lines`, `delegation_event_lines`,
`continuity_text`.

Bash, through the CLI (JSON out; exit 2 on a refusal, 3 on a lost claim):

```bash
python3 "$SCRIPT_DIR/../../solar-state/scripts/solar_state.py" task claim "$TASK_ID" --worker "$$"
python3 "$SCRIPT_DIR/../../solar-state/scripts/solar_state.py" task show "$TASK_ID"
python3 "$SCRIPT_DIR/../../solar-state/scripts/solar_state.py" status   # says why it would refuse
```

## The rules that keep it the owner

1. **Only this skill opens `state.sqlite`.** Nobody else writes SQL against it.
2. **It imports nothing but `solar-paths`.**
3. **Every operation holds the shared lock from start to finish**; a cutover
   holds it exclusive. Nobody checks before and writes after.
4. **This code only speaks `STATE_FORMAT=sqlite`.** In a session, any other
   value, a missing base or an older schema refuses with `StateUnavailable`
   (only a cutover upgrades a base, see 5). It never falls back to reading the
   old files.
5. **Schema migrations run only inside a cutover** (`cutover()`, exclusive lock,
   owner checked), with a copy of the base first, once nothing else is running;
   an update may replace the code under that same lock (`migrate --apply-hook`). A session never upgrades under other
   readers. **A released migration never changes**: v1 is pinned by a test;
   changes go in a new version. A migration runs inside a transaction, so it
   uses no `VACUUM`, `PRAGMA`, `ATTACH` or transaction control.
6. **What comes in verbatim goes out verbatim.** A task's frontmatter is
   stored as `[key, text after the colon]` in order, and the columns are a
   projection of it, rewritten in the same transaction. Audit lines, mandate
   events and the continuity document are stored as the text they were.
7. **One id per task, and it must be a file name.** A frontmatter `id` that
   differs from the one given, a key that appears twice, or an id with a path
   separator, a control character or a climbing `..` is refused. The cutover
   checks every destination again on the way out: ids and file names are data.

## Cutover

`scripts/solar_state_cutover.py` moves a runtime from files to the base and
back. Both directions hold the exclusive lock throughout, wait for anything
still running (an active task, a live executor — a reused pid does not count —
or old router / async-tasks code), copy the sources aside, import or export,
verify, and only then change the format and move the old files aside.

```bash
python3 scripts/solar_state_cutover.py rehearse          # import into a throwaway base, verify; touches nothing
SOLAR_STATE_ALLOW_CUTOVER=1 python3 scripts/solar_state_cutover.py migrate
SOLAR_STATE_ALLOW_CUTOVER=1 python3 scripts/solar_state_cutover.py rollback
```

- **Migrate.** Tasks take the status of the folder they sit in. Logs are copied
  to `task-logs/`. Task folders, handles, subtask plans, cancellations and logs
  move to `async-tasks.migrated-<stamp>/`; `tmp/`, `hooks/` and anything unknown
  stay. The audit, continuity and mandate streams are renamed
  `*.migrated-<stamp>`. The originals are also copied to `pre-state-<stamp>/`.
  Killed at any step, running it again completes it. A run that finds
  `STATE_FORMAT=sqlite` checks the marker and the base first; a missing marker
  or base is refused at once. A base that is only behind in schema is upgraded
  once nothing runs (up to the wait limit if sessions are alive), in one
  transaction (backup in `pre-migration/`, removed if the upgrade fails). An
  unreadable, damaged or newer base is refused, and so is a base whose version
  number does not match its content.
  The move is finished only once `state-migration.json` records `moved`, or,
  without that field, once every original source is aside. That list is the
  one recorded in the marker, or, for an older marker, the files in
  `pre-state-<stamp>/`. One aside name is not enough, and the list is not
  read from the current base. Absence of the live file is not that record:
  a source deleted before it was set aside is still refused. The marker is
  replaced from a temporary file, so a crash during the write leaves the
  previous marker in place. When the move is finished and no
  old-format file is still in its original place, the base is the source of
  truth: the run returns already, without comparing those files, so the caller
  can record the new install. Empty directories recreated in the old places
  are still put away. `.DS_Store` is not an old-format file. While an
  old-format file is still in place, it waits for running code and brings in
  what old code wrote meanwhile (new tasks with their children, a child that
  arrives later for a parent that already named it, logs, a clean tail of
  audit or mandate lines) before moving them. Anything else — a task, log or
  subtask plan that changed, a shortened or rewritten audit or mandate stream,
  a different continuity, or a source that is neither still in place nor
  already under `*.migrated-<stamp>` — is refused, and nothing is moved aside.
  A real file that reappears in an old folder still takes that full resume.
- **Rollback.** Writes every task back under its original file name, restores
  logs, subtask plans, cancellations, audit (an empty file comes back empty),
  continuity and mandate streams (an empty stream comes back empty). Everything is written to a staging folder
  and verified there; only then the files move into place, listed with their
  hashes in `state-rollback.json`. Killed halfway, the next run removes what it
  had placed — only files still byte for byte what it wrote — and starts over;
  killed after the format changed, the next run finishes. A copy of the base
  goes to `pre-rollback-<stamp>/`. It refuses to overwrite a file that exists.
- **Stopping and starting** what Solar runs is the caller's job: this skill
  imports only `solar-paths`.

## Backups

- Before each schema migration: `state-backups/pre-migration/`, never rotated.
- Daily: `state-backups/daily/`, 7 kept. Taken when a session opens and the
  newest copy is older than 24 h, so it does not depend on the orchestrator.
  A copy that fails is a warning in the log, and the same process retries it after
  10 minutes; the session goes on without it.
- `inspect_backup(path)` opens a copy read-only and reports schema, integrity
  and counts.

## Console task detail

`runtime_views.console_task_detail(store, task_id, full=False)` reads one task on
demand through a read session and never writes. It returns `id`, `context`,
`context_error` and `configuration`, or `None` for an unknown id.

- `context` holds only stored keys: `workspace_id`, `agent`, `planet`,
  `responsibility`, `agent_contract` and `continuity_checkpoint`, decoded by
  `task_checkpoint(raw)`, the parser the MCP task views share.
- `context_error` is `None` or a stable code: `checkpoint_invalid` (the
  checkpoint is not a JSON object) or `frontmatter_unreadable` (the stored
  frontmatter cannot be decoded). Either way `context` is `None`; `configuration`
  is still returned when readable, else `{}`.
- `configuration` holds the stored schedule keys (`scheduled_time`,
  `scheduled_weekdays`, `scheduled_timezone`, `recurring`,
  `recurring_max_runs`, `resources`, `cleanup_required`, `cleanup_timeout`).
- With `full=True`, `record` adds the complete row, including columns added later;
  if the frontmatter cannot be decoded, it keeps the frontmatter as stored text.

Recorded evidence does not verify an effect or authorize a retry. Scheduling uses
the registered `task.schedule` operation; this projection never writes or queues.

## Derived child authorization

`Session.materialize_children(parent_id, declarations, token=...)` is the only
worker path to enqueue derived children. Version 1 validates approved review
templates and immutable inputs; version 2 validates writing templates and bounded
parent authority. Children, snapshots, links and provenance commit together.
Native writing children inherit the parent's provider configuration (pinned or
runtime priority), within its approved provider ceiling. Measured native writers
on macOS use the whole physical workspace; narrower scopes are refused. See the
[writing-subtask contract](../solar-async-tasks/references/task-with-subtasks.md).
`Session.execution_snapshot` validates the current ID/token and approval;
`task_reprepare` releases that exact claim after invalid inputs. `synthesis_begin`
records one synthesis attempt after terminal children. See the
[restricted review contract](../../docs/restricted-review-profile.md).

## Continuation (issue #209)

`Session.continuation_prepare` stores one draft task and its wait in a single
`BEGIN IMMEDIATE` transaction (`_insert_on`, never a nested `task_create`);
`continuation_resolve` records the decision and its receipt together;
`continuation_view` and `continuation_receipt` are read-only. The first claim writes a
durable marker with the move to `active` (`_continuation_consume`), and claims, queue
approval, requeue, adoption and `execution_snapshot` share `_continuation_reason`. Contract:
[continuation](../../docs/continuation-contract.md). Schema v12 adds durable delivery state to v11 question messages.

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

`token_usage.py` is an internal, side-effect-free measurement selector/projector; the router writes through Session methods, never directly to SQLite. See [scope and semantics](../../docs/task-token-usage.md).
