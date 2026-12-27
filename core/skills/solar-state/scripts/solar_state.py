#!/usr/bin/env python3
"""Solar runtime state: what is there. `solar-paths` says where.

One SQLite file, `<runtime>/state.sqlite`, holds the state more than one
component reads: tasks, the router audit, cross-channel continuity and the
events of A3 mandates. This module is the only thing that opens it.

Two guards, with different jobs:

- `<runtime>/state.lock` (flock). Every operation holds it *shared* from
  start to finish — check, read, write, commit. A cutover (`cutover()`) holds
  it *exclusive* for its whole length. Nobody can check before and write after.
  The OS releases it if the process dies.
- `<runtime>/STATE_FORMAT`, read inside the lock. This code only speaks
  `sqlite`; any other value refuses. It is what keeps things closed when a
  cutover dies halfway: the lock goes, the format stays `files`.

Schema migrations run only inside a cutover, with a backup first. A session
that finds an older schema refuses instead of upgrading under readers.

Tasks keep their frontmatter as an ordered list of `[key, text after the
colon]`, so a task exports byte for byte. The columns are a projection of that
list for queries, rewritten by this module in the same transaction.

Imports nothing but `solar-paths`.
"""

from __future__ import annotations

import argparse
import json
import hashlib
import logging
import os
import posixpath
import re
import sqlite3
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

_PATHS_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "solar-paths" / "scripts"
if str(_PATHS_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_PATHS_SCRIPTS))

import solar_runtime  # noqa: E402

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock
    fcntl = None  # type: ignore[assignment]


FORMAT_SQLITE = "sqlite"
FORMAT_FILES = "files"
DB_NAME = "state.sqlite"
LOCK_NAME = "state.lock"
FORMAT_NAME = "STATE_FORMAT"
OWNER_NAME = "workspace-owner.json"
CUTOVER_MARKER = "state-cutover.json"
BACKUP_DIR = "state-backups"
DAILY_KEEP = 7
DAILY_MAX_AGE_SEC = 24 * 3600
DEFAULT_LOCK_TIMEOUT = float(os.environ.get("SOLAR_STATE_LOCK_TIMEOUT", "30"))
MAINTENANCE_NAME = "maintenance.json"
CLEANUP_HOLDS_NAME = "async-tasks/supervisor/cleanup-holds.json"
CAPACITY_MAX = 5
LEASE_SECONDS = int(os.environ.get("SOLAR_TASK_LEASE_SECONDS", "300"))

STATUSES = ("draft", "planned", "queued", "active", "completed", "error", "archived", "cancelled")

# Every move the async-tasks scripts make today, and nothing else.
TRANSITIONS = (
    ("draft", "planned"), ("draft", "queued"), ("draft", "cancelled"), ("draft", "archived"),
    ("planned", "queued"), ("planned", "draft"), ("planned", "cancelled"), ("planned", "archived"),
    ("queued", "active"), ("queued", "error"), ("queued", "cancelled"),
    ("queued", "draft"),         # approval withdrawn: task.return_to_draft
    ("active", "completed"), ("active", "error"), ("active", "cancelled"),
    ("active", "queued"),        # a parent goes back to wait for its subtasks
    ("completed", "queued"),     # recurring task, next run
    ("completed", "archived"),   # recurring task, max runs reached
    ("error", "queued"), ("error", "draft"), ("error", "archived"), ("error", "cancelled"),
    ("cancelled", "archived"),
)
CREATE_STATUSES = ("draft", "planned", "queued")
# A dependency in one of these is finished. The folder used to say the same.
TERMINAL_STATUSES = frozenset({"completed", "archived", "error", "cancelled"})
SCHEDULE_MARGIN_MIN = 15
_PRIORITY_RANK = {"high": 2, "normal": 1, "low": 0}

# Frontmatter keys projected to columns: the ones transitions and queries use.
COLUMN_KEYS = (
    "title", "priority", "created", "updated", "completed_at", "scheduled_time",
    "provider", "parent_task_id", "origin_channel", "origin_chat_id",
    "origin_request_id", "origin_thread_id", "origin_run_id",
    "object", "scope", "effect", "notify_when", "recurring",
)
# Internal columns a transition may set besides the status. Nothing else reaches SQL.
TRANSITION_COLUMNS = ("claimed_by", "claimed_at", "pid", "log_path")
# Set once when an existing task enters the base.
IMPORT_COLUMNS = ("log_path", "source_name")

MIGRATIONS: tuple[str, ...] = (
    # v1
    """
    CREATE TABLE statuses (name TEXT PRIMARY KEY);
    CREATE TABLE transitions (
        from_status TEXT NOT NULL REFERENCES statuses(name),
        to_status   TEXT NOT NULL REFERENCES statuses(name),
        PRIMARY KEY (from_status, to_status)
    );
    CREATE TABLE tasks (
        id                TEXT PRIMARY KEY,
        status            TEXT NOT NULL REFERENCES statuses(name),
        title TEXT, priority TEXT, created TEXT, updated TEXT, completed_at TEXT,
        scheduled_time TEXT, provider TEXT, parent_task_id TEXT,
        origin_channel TEXT, origin_chat_id TEXT, origin_request_id TEXT,
        origin_thread_id TEXT, origin_run_id TEXT,
        object TEXT, scope TEXT, effect TEXT, notify_when TEXT,
        recurring         INTEGER NOT NULL DEFAULT 0,
        frontmatter       TEXT NOT NULL,          -- JSON [[key, text after ':'], ...]
        body              TEXT NOT NULL DEFAULT '',
        log_path TEXT, pid INTEGER, claimed_by TEXT, claimed_at TEXT,
        row_version       INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX tasks_status ON tasks(status, priority, created);
    CREATE INDEX tasks_parent ON tasks(parent_task_id);
    CREATE INDEX tasks_origin_request ON tasks(origin_request_id);
    CREATE TABLE task_links (
        parent_id   TEXT NOT NULL REFERENCES tasks(id) DEFERRABLE INITIALLY DEFERRED,
        child_id    TEXT NOT NULL REFERENCES tasks(id) DEFERRABLE INITIALLY DEFERRED,
        subtask_key TEXT,
        PRIMARY KEY (parent_id, child_id)
    );
    CREATE TABLE task_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL, ts TEXT NOT NULL,
        from_status TEXT, to_status TEXT NOT NULL, actor TEXT
    );
    CREATE TABLE audit (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT, event TEXT, router_id TEXT,
        row TEXT NOT NULL                          -- the JSON line, verbatim
    );
    CREATE INDEX audit_event ON audit(event, ts);
    CREATE TABLE continuity (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        data TEXT NOT NULL,                        -- the JSON document, verbatim
        updated_at TEXT NOT NULL
    );
    CREATE TABLE delegation_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        mandate TEXT NOT NULL,
        stream TEXT NOT NULL CHECK (stream IN ('events', 'shadow')),
        ts TEXT,
        row TEXT NOT NULL                          -- the JSON line, verbatim
    );
    CREATE INDEX delegation_events_mandate ON delegation_events(mandate, stream, seq);
    """,
    # v2: what the cutover needs to give files back exactly
    """
    ALTER TABLE tasks ADD COLUMN source_name TEXT;   -- the file it came from, for a rollback
    CREATE TABLE subtask_plans (
        parent_id TEXT PRIMARY KEY,
        plan      TEXT NOT NULL                    -- the declared children, JSON verbatim
    );
    CREATE TABLE cancellation_requests (
        task_id      TEXT PRIMARY KEY,
        requested_at TEXT NOT NULL
    );
    CREATE TABLE delegation_streams (              -- a stream exists even when it is empty
        mandate TEXT NOT NULL,
        stream  TEXT NOT NULL CHECK (stream IN ('events', 'shadow')),
        PRIMARY KEY (mandate, stream)
    );
    """,
    # v3: an empty audit file is still a file; rollback must bring it back
    """
    CREATE TABLE audit_source (                    -- the audit file existed, even with no lines
        id INTEGER PRIMARY KEY CHECK (id = 1)
    );
    """,
    # v4: the console projection lives in the base
    """
    CREATE VIEW console_tasks AS
    SELECT id,
           CASE status WHEN 'draft' THEN 'drafts' ELSE status END AS state,
           title, created AS created_at, COALESCE(updated, created) AS timestamp,
           provider, origin_channel AS origin, origin_thread_id,
           recurring, log_path
    FROM tasks
    WHERE status IN ('draft', 'queued', 'active', 'error', 'completed', 'cancelled');
    CREATE VIEW console_task_counts AS
    SELECT state, COUNT(*) AS n, COALESCE(SUM(recurring), 0) AS recurring
    FROM console_tasks GROUP BY state;
    CREATE VIEW console_audit AS
    SELECT seq, ts, event, router_id,
           json_extract(row, '$.status') AS status,
           json_extract(row, '$.provider') AS provider,
           json_extract(row, '$.request_id') AS request_id,
           json_extract(row, '$.user_id') AS user_id,
           json_extract(row, '$.duration_ms') AS duration_ms,
           json_extract(row, '$.channel') AS channel
    FROM audit;
    """,
    # v5: an approved task can be returned to draft. The table is seeded once, by v1,
    # and every gate reads the table: without this row an existing base would refuse it.
    # Idempotent, and it never touches `tasks`.
    """
    INSERT OR IGNORE INTO transitions (from_status, to_status) VALUES ('queued', 'draft')
    """,
    # v6: execution reservations. One policy row (applied configuration, initial capacity 1),
    # one reservation per active task with its execution token and lease, what each reservation
    # holds (scopes, resources), the provenance of a derived authorization, and the clock of an
    # exclusive task that waits for the others to drain. No row of `tasks` is touched.
    """
    CREATE TABLE async_policy (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        revision INTEGER NOT NULL,
        global_capacity INTEGER NOT NULL CHECK (global_capacity BETWEEN 1 AND 5),
        provider_capacity TEXT NOT NULL,
        exclusive_wait_seconds INTEGER NOT NULL CHECK (exclusive_wait_seconds >= 1),
        enabled_reader_profiles TEXT NOT NULL,
        applied_at TEXT NOT NULL,
        applied_by TEXT,
        proposal_digest TEXT
    );
    INSERT INTO async_policy (id, revision, global_capacity, provider_capacity,
                              exclusive_wait_seconds, enabled_reader_profiles, applied_at, applied_by)
    VALUES (1, 0, 1, '{}', 60, '[]', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'), 'migration');
    CREATE TABLE execution_reservations (
        token TEXT PRIMARY KEY,
        task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
        worker TEXT,
        provider TEXT NOT NULL DEFAULT '',
        access_class TEXT NOT NULL CHECK (access_class IN ('exclusive', 'declared')),
        policy_revision INTEGER NOT NULL,
        handoff INTEGER NOT NULL DEFAULT 0,
        claimed_at TEXT NOT NULL,
        heartbeat_at TEXT NOT NULL,
        lease_expires_at TEXT NOT NULL,
        owner_pid INTEGER,
        owner_started TEXT
    );
    CREATE TABLE reservation_scopes (
        token TEXT NOT NULL REFERENCES execution_reservations(token) ON DELETE CASCADE ON UPDATE CASCADE,
        path TEXT NOT NULL,
        mode TEXT NOT NULL CHECK (mode IN ('read', 'write')),
        PRIMARY KEY (token, path, mode)
    );
    CREATE TABLE reservation_resources (
        token TEXT NOT NULL REFERENCES execution_reservations(token) ON DELETE CASCADE ON UPDATE CASCADE,
        name TEXT NOT NULL,
        PRIMARY KEY (token, name)
    );
    CREATE TABLE task_authorizations (
        task_id TEXT PRIMARY KEY REFERENCES tasks(id),
        kind TEXT NOT NULL CHECK (kind IN ('derived')),
        parent_id TEXT NOT NULL,
        parent_digest TEXT NOT NULL,
        manifest_digest TEXT NOT NULL,
        child_key TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        UNIQUE (parent_id, child_key)
    );
    CREATE TABLE claim_waits (
        task_id TEXT PRIMARY KEY,
        first_blocked_at TEXT NOT NULL,
        reason TEXT,
        drain_started_at TEXT
    )
    """,
)

# v7 keeps cleanup exclusion and deferred release in the same database as claims.
MIGRATIONS += ("""
    CREATE TABLE execution_lifecycle (
        token TEXT PRIMARY KEY REFERENCES execution_reservations(token) ON DELETE CASCADE ON UPDATE CASCADE,
        ending_at TEXT
    );
    CREATE TABLE execution_groups (
        token TEXT NOT NULL REFERENCES execution_reservations(token) ON DELETE CASCADE ON UPDATE CASCADE,
        pgid INTEGER NOT NULL,
        PRIMARY KEY (token, pgid)
    );
    CREATE TABLE execution_cleanup_holds (
        task_id TEXT PRIMARY KEY,
        payload TEXT NOT NULL
    )
""",)

# v8: public activation identity and durable CLI token evidence, outside task approval fields.
MIGRATIONS += ("""
    ALTER TABLE execution_reservations ADD COLUMN execution_id TEXT;
    UPDATE execution_reservations SET execution_id = lower(hex(randomblob(16)));
    CREATE TABLE token_attempts (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        execution_id TEXT NOT NULL,
        router_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        requested_model TEXT,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT NOT NULL DEFAULT 'prepared',
        capture_error TEXT,
        binary TEXT,
        cli_version TEXT
    );
    CREATE INDEX token_attempts_task ON token_attempts(task_id, started_at);
    CREATE UNIQUE INDEX token_attempts_live ON token_attempts(execution_id) WHERE finished_at IS NULL;
    CREATE TABLE token_observations (
        attempt_id TEXT NOT NULL REFERENCES token_attempts(id),
        position INTEGER NOT NULL,
        captured_at TEXT NOT NULL,
        payload TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        PRIMARY KEY (attempt_id, position)
    )
""",)

# v9: recover a failed task for editing without exposing it to the queue first.
# No task or standing approval is changed by this migration.
MIGRATIONS += ("""
    INSERT OR IGNORE INTO transitions (from_status, to_status) VALUES ('error', 'draft')
""",)

# v10 (issue #209): one task prepared together with a versioned human-decision wait. Additive: no
# existing table or row changes. Code that speaks v9 refuses a v10 base (`_open_ready`), so it
# cannot claim a task whose admission now depends on these rows.
MIGRATIONS += ("""
    CREATE TABLE continuations (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL UNIQUE REFERENCES tasks(id),
        workspace_id TEXT NOT NULL,
        workspace_path TEXT NOT NULL,
        planet_path TEXT NOT NULL,
        work_ref TEXT NOT NULL,
        step_id TEXT NOT NULL,
        prep_fingerprint TEXT NOT NULL,
        task_fingerprint TEXT NOT NULL,
        proposal_ref TEXT NOT NULL,
        proposal_digest TEXT NOT NULL,
        claim_before TEXT,
        escalation_ref TEXT,
        revision INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'approved', 'rejected')),
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        first_claim_at TEXT,
        UNIQUE (workspace_id, planet_path, work_ref, step_id)
    );
    CREATE TABLE continuation_receipts (
        continuation_id TEXT NOT NULL UNIQUE REFERENCES continuations(id),
        request_key TEXT NOT NULL,
        payload_fingerprint TEXT NOT NULL,
        outcome TEXT NOT NULL CHECK (outcome IN ('approve', 'reject')),
        recorded_at TEXT NOT NULL,
        receipt TEXT NOT NULL,
        PRIMARY KEY (continuation_id, request_key)
    )
""",)

# v11: the question a wait asks and everything exchanged about it. Additive over v10, which was already
# installed once: nothing of v10 is rewritten.
MIGRATIONS += ("""
    ALTER TABLE continuations ADD COLUMN question TEXT;
    CREATE TABLE continuation_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        continuation_id TEXT NOT NULL REFERENCES continuations(id),
        direction TEXT NOT NULL CHECK (direction IN ('out', 'in')),
        kind TEXT NOT NULL CHECK (kind IN ('question', 'comment', 'decision')),
        channel TEXT NOT NULL,
        conversation TEXT NOT NULL,
        message_ref TEXT,
        proposal_digest TEXT,
        task_fingerprint TEXT,
        revision INTEGER,
        text TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    );
    CREATE UNIQUE INDEX continuation_messages_ref ON continuation_messages
        (continuation_id, direction, channel, conversation, message_ref) WHERE message_ref IS NOT NULL;
    CREATE INDEX continuation_messages_chat ON continuation_messages (channel, conversation, direction, id)
""",)

# v12: legacy outgoing rows already represent a send, even when its id was lost.
MIGRATIONS += ("""
    ALTER TABLE continuation_messages ADD COLUMN delivery TEXT
        CHECK (delivery IN ('uncertain', 'failed', 'sent'));
    UPDATE continuation_messages SET delivery = 'sent' WHERE direction = 'out'
""",)

# v13: information waits on existing executions, independent of proposal decisions.
MIGRATIONS += ("""
    CREATE TABLE task_input_questions (
        id INTEGER PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        approval_version TEXT NOT NULL,
        provider TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        question TEXT NOT NULL,
        checkpoint TEXT NOT NULL,
        asked_at TEXT NOT NULL,
        question_ref TEXT,
        reply_ref TEXT,
        answer TEXT,
        answered_at TEXT,
        closed_at TEXT,
        UNIQUE (chat_id, question_ref),
        UNIQUE (chat_id, reply_ref)
    );
    CREATE INDEX task_input_history ON task_input_questions (task_id, approval_version, id);
    CREATE UNIQUE INDEX task_input_pending ON task_input_questions (task_id)
        WHERE answer IS NULL AND closed_at IS NULL
""",)

SCHEMA_VERSION = len(MIGRATIONS)


class StateError(Exception):
    """Base for refusals the caller should show, not crash on."""


class StateUnavailable(StateError):
    """Wrong format, missing base or other schema: this runtime is not on solar-state."""


class StateBusy(StateError):
    """The lock was not granted in time (a cutover is running)."""


class TransitionRefused(StateError):
    """The task is not where the caller expected, or the move is not allowed."""


class TaskChanged(StateError):
    """The task changed after the caller read it (optimistic lock on `row_version`)."""


class TaskAuthorizationRefused(TransitionRefused):
    """An authorization prerequisite failed, with read-only recovery evidence."""

    def __init__(self, readiness: dict):
        self.readiness = readiness
        self.code = readiness["code"]
        super().__init__(readiness["message"])


class TaskPrefixError(StateError):
    """An operator-typed task id matched no task, matched more than one, or is too short to trust."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class FormatError(StateError):
    """A task document that does not follow the frontmatter contract."""


class StaleToken(TransitionRefused):
    """The execution token is missing or is not the one of the current reservation."""


class ReviewInputsInvalid(StateError):
    """The approval, provenance, cancellation or profile of an execution no longer holds. Only this
    (never a busy or unavailable base) may send a task back to preparation."""


class PolicyInvalid(StateError):
    """A proposed execution policy is refused; the applied one stays."""


class ProposalChanged(PolicyInvalid):
    """The proposal is not the document that was approved (its digest differs)."""


class ProposalMissing(PolicyInvalid):
    """There is no proposal file to apply."""


class ContinuationError(StateError):
    """A continuation (issue #209) refusal with a stable `code`. It is deliberately not a
    `ReviewInputsInvalid`: a business-wait failure must never enter review-input recovery."""

    def __init__(self, code: str, message: Optional[str] = None, **details):
        super().__init__(message or code)
        self.code = code
        self.details = details


class ContinuationInvariantBroken(ContinuationError):
    """The executor found a bound task whose continuation invariant no longer holds."""


class ProposalPublishedUnaudited(Exception):
    """The proposal file was replaced but its transaction did not commit, so no audit row exists."""

    def __init__(self, path, revision, cause: BaseException):
        super().__init__(f"the proposal for revision {revision} was published at {path} but its audit "
                         f"event was not recorded ({cause})")
        self.path, self.revision = path, revision


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def _root(root: Optional[os.PathLike[str] | str]) -> Path:
    return Path(root) if root is not None else solar_runtime.runtime_root()


def db_path(root=None) -> Path:
    return _root(root) / DB_NAME


def format_path(root=None) -> Path:
    return _root(root) / FORMAT_NAME


def read_format(root=None) -> Optional[str]:
    try:
        return format_path(root).read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _unique_sibling(path: Path, label: str) -> Path:
    stamp = _stamp()
    candidate = path.with_name(f"{path.name}.{label}-{stamp}")
    n = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.{label}-{stamp}-{n}")
        n += 1
    return candidate


# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------

def _lock_wait(handle, exclusive: bool, timeout: float) -> None:
    if fcntl is None:
        return
    mode = (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB
    deadline = time.monotonic() + timeout
    while True:
        try:
            fcntl.flock(handle.fileno(), mode)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                kind = "exclusive" if exclusive else "shared"
                raise StateBusy(f"{kind} state lock not granted in {timeout:g}s "
                                "(a cutover may be running)") from None
            time.sleep(0.02)


@contextmanager
def _flock(root: Path, exclusive: bool, timeout: float) -> Iterator[None]:
    root.mkdir(parents=True, exist_ok=True)
    handle = open(root / LOCK_NAME, "a+", encoding="utf-8")
    try:
        _lock_wait(handle, exclusive, timeout)
        yield
    finally:
        handle.close()  # closing releases the flock


@contextmanager
def _flock_existing(root: Path, timeout: float) -> Iterator[None]:
    """Shared lock on the state.lock that is already there. Never creates it."""
    lock = root / LOCK_NAME
    if not lock.is_file():
        raise StateUnavailable("state.lock is missing")
    try:
        handle = open(lock, "r", encoding="utf-8")
    except OSError as exc:
        raise StateUnavailable(f"state.lock is missing ({exc})") from None
    try:
        _lock_wait(handle, exclusive=False, timeout=timeout)
        yield
    finally:
        handle.close()


def _connect_readonly(path: Path) -> sqlite3.Connection:
    """Read the base without creating a journal, a wal, or a backup.

    A checkpointed base has no wal file. Opening that with immutable=1 does
    not create one. When a writer has left a wal, the read uses it and does
    not add a new file. The shared state.lock is what keeps a cutover out.

    A writer that already holds the shared lock can create the wal after this
    existence check and before SQLite opens the file. The read then keeps an
    immutable contract on a file that is no longer immutable. That window is
    accepted: SQLite returns an error or a stale snapshot and does not write
    the base. The next read sees the wal and opens it read-only. A cutover
    cannot start while this lock is held.
    """
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    flag = "mode=ro" if wal.exists() or shm.exists() else "mode=ro&immutable=1"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?{flag}", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _open_readonly(base: Path) -> Session:
    path = db_path(base)
    if not path.is_file():
        raise StateUnavailable(f"{path} is missing although the format says sqlite")
    conn = _connect_readonly(path)
    try:
        version = _schema_version(conn)
        if version != SCHEMA_VERSION:
            raise StateUnavailable(
                f"state schema v{version}, this code speaks v{SCHEMA_VERSION}: "
                "the schema migration has not run")
        return Session(conn, base)
    except Exception:
        conn.close()
        raise


# ---------------------------------------------------------------------------
# Workspace owner. The path is not the identity. claim_owner never opens
# .solar/settings.json: Solar Client persists the id there.
# ---------------------------------------------------------------------------

def owner_path(root=None) -> Path:
    return _root(root) / OWNER_NAME


def _path_exists(value: str) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    return Path(text).exists()


def _same_path(left: str, right: str) -> bool:
    if not str(left or "").strip() or not str(right or "").strip():
        return False
    try:
        return solar_runtime.canonical(left) == solar_runtime.canonical(right)
    except OSError:
        return False


def _read_owner_file(root: Path) -> Optional[dict]:
    path = root / OWNER_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateUnavailable(f"workspace owner file is unreadable: {exc}") from None
    if not isinstance(data, dict) or not str(data.get("workspace_id") or "").strip():
        raise StateUnavailable(f"workspace owner file has no workspace_id: {path}")
    return data


def _write_owner_file(root: Path, workspace_id: str, path: str) -> None:
    payload = {
        "workspace_id": workspace_id,
        "path": path,
        "claimed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    root.mkdir(parents=True, exist_ok=True)
    dest = root / OWNER_NAME
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dest)


def _owner_refusal(owner_id: str, owner_path_s: str) -> StateUnavailable:
    return StateUnavailable(
        f"this runtime belongs to workspace {owner_id} at {owner_path_s}")


def claim_owner(workspace, workspace_id: Optional[str] = None, *, rebind: bool = False,
                root=None, timeout: float = DEFAULT_LOCK_TIMEOUT) -> dict:
    """Create or adopt the owner file. Does not read or write settings.json."""
    base = _root(root)
    caller = str(solar_runtime.canonical(workspace))
    supplied = str(workspace_id or "").strip() or None
    with _flock(base, exclusive=True, timeout=timeout):
        current = _read_owner_file(base)
        if current is None:
            new_id = supplied or str(uuid.uuid4())
            _write_owner_file(base, new_id, caller)
            return dict(action="created", workspace_id=new_id, path=caller)
        owner_id = str(current["workspace_id"])
        owner_path_s = str(current.get("path") or "")
        if supplied and supplied != owner_id:
            raise _owner_refusal(owner_id, owner_path_s)
        if _same_path(owner_path_s, caller):
            return dict(action="unchanged", workspace_id=owner_id, path=owner_path_s)
        if not _path_exists(owner_path_s):
            if supplied != owner_id:
                raise StateUnavailable(
                    "the recorded workspace path is gone; pass its workspace_id to rebind")
            _write_owner_file(base, owner_id, caller)
            return dict(action="rebound", workspace_id=owner_id, path=caller,
                        previous_path=owner_path_s)
        if rebind and supplied == owner_id:
            _write_owner_file(base, owner_id, caller)
            return dict(action="rebound", workspace_id=owner_id, path=caller,
                        previous_path=owner_path_s)
        raise StateUnavailable(
            f"this runtime belongs to {owner_path_s}; {caller} is a copy, not a move")


def owner_record(root=None, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Optional[dict]:
    """The owner file as stored, without checking the caller. Repair reads this."""
    base = _root(root)
    with _flock(base, exclusive=False, timeout=timeout):
        current = _read_owner_file(base)
        return dict(current) if current else None


def replace_owner_id(workspace_id: str, root=None,
                     timeout: float = DEFAULT_LOCK_TIMEOUT) -> dict:
    """Point the owner file at another id. Only claim-runtime --keep settings."""
    new_id = str(workspace_id or "").strip()
    if not new_id:
        raise StateUnavailable("replace_owner_id requires a workspace_id")
    base = _root(root)
    with _flock(base, exclusive=True, timeout=timeout):
        current = _read_owner_file(base)
        if current is None:
            raise StateUnavailable("this runtime has no workspace owner")
        path = str(current.get("path") or "")
        _write_owner_file(base, new_id, path)
        return dict(action="id-replaced", workspace_id=new_id, path=path)


def _caller_workspace() -> tuple[str, str]:
    raw = os.environ.get("SOLAR_WORKSPACE", "").strip()
    if not raw:
        raise StateUnavailable(
            "SOLAR_WORKSPACE is not set; this runtime will not serve an unknown workspace "
            "(export SOLAR_WORKSPACE=/path/to/workspace and retry)")
    workspace = solar_runtime.canonical(raw)
    settings = workspace / ".solar" / "settings.json"
    try:
        data = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise StateUnavailable(f"cannot read workspace_id from {settings}: {exc}") from None
    if not isinstance(data, dict):
        raise StateUnavailable(f"cannot read workspace_id from {settings}")
    workspace_id = str(data.get("workspace_id") or "").strip()
    if not workspace_id:
        raise StateUnavailable(f"no workspace_id in {settings}")
    return workspace_id, str(workspace)


def _require_owner(base: Path) -> None:
    caller_id, caller_path = _caller_workspace()
    current = _read_owner_file(base)
    if current is None:
        raise StateUnavailable("this runtime has no workspace owner")
    owner_id = str(current["workspace_id"])
    owner_path_s = str(current.get("path") or "")
    if caller_id != owner_id or not _same_path(owner_path_s, caller_path):
        raise _owner_refusal(owner_id, owner_path_s)


# ---------------------------------------------------------------------------
# Connection and schema
# ---------------------------------------------------------------------------

def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def schema_dump(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL "
        "AND name NOT LIKE 'sqlite_%' ORDER BY type, name").fetchall()
    return [(r[0], r[1]) for r in rows]


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except sqlite3.IntegrityError as exc:
        conn.execute("ROLLBACK")
        raise StateError(f"refused by the base: {exc}") from None
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

def backup_dir(root=None, kind: str = "daily") -> Path:
    return _root(root) / BACKUP_DIR / kind


def _backup_to(conn: sqlite3.Connection, folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / name
    tmp = folder / f".{name}.partial"
    try:
        dest = sqlite3.connect(str(tmp))
        try:
            conn.backup(dest)
        finally:
            dest.close()
        os.replace(tmp, final)
    except BaseException:
        # A partial copy left behind on a full disk would make the next attempt fail too.
        for leftover in (tmp, folder / f"{tmp.name}-journal"):
            try:
                leftover.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    return final


def _rotate(folder: Path, keep: int) -> None:
    copies = sorted(folder.glob("state-*.sqlite"))
    for old in copies[:-keep] if len(copies) > keep else []:
        old.unlink(missing_ok=True)


def backup_now(conn: sqlite3.Connection, root=None, kind: str = "daily") -> Path:
    path = _backup_to(conn, backup_dir(root, kind), f"state-{_stamp()}.sqlite")
    if kind == "daily":
        _rotate(path.parent, DAILY_KEEP)
    return path


def backup_if_due(conn: sqlite3.Connection, root=None,
                  max_age: float = DAILY_MAX_AGE_SEC) -> Optional[Path]:
    """Daily copy that does not depend on the orchestrator tick being alive."""
    folder = backup_dir(root, "daily")
    newest = max((p.stat().st_mtime for p in folder.glob("state-*.sqlite")), default=0.0)
    if time.time() - newest < max_age:
        return None
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".lock", "a+", encoding="utf-8") as guard:
        if fcntl is not None:
            try:
                fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return None  # another process is taking today's copy
        newest = max((p.stat().st_mtime for p in folder.glob("state-*.sqlite")), default=0.0)
        if time.time() - newest < max_age:
            return None
        return backup_now(conn, root, "daily")


# After a failed daily copy there is a wait before the next try: sessions open many times a second
# and each attempt copies the whole base. The time of the lock file tells the other processes, and
# setting it needs no space on a full disk; without it the wait is only this process's.
BACKUP_RETRY_SEC = 600.0
_backup_retry_at: dict[str, float] = {}


def _daily_backup(conn: sqlite3.Connection, base: Path) -> None:
    """The daily copy of a session. A copy that fails is a warning: the state itself is fine."""
    key = str(base)
    if time.monotonic() < _backup_retry_at.get(key, 0.0):
        return
    lock = backup_dir(base, "daily") / ".lock"
    try:
        if 0 <= time.time() - lock.stat().st_mtime < BACKUP_RETRY_SEC:
            return
    except OSError:
        pass
    try:
        if backup_if_due(conn, base) is not None:
            try:
                os.utime(lock, (0, 0))           # a recent time means a failed try, never a good copy
            except OSError:
                pass
        _backup_retry_at.pop(key, None)
    except (OSError, sqlite3.Error) as exc:
        _backup_retry_at[key] = time.monotonic() + BACKUP_RETRY_SEC
        try:
            os.utime(lock)
        except OSError:
            pass
        _LOG.warning("daily_backup_failed folder=%s error=%s: the session continues without today's copy",
                     backup_dir(base, "daily"), exc)


def inspect_backup(path: os.PathLike[str] | str) -> dict:
    """Open a copy read-only and say what is in it: the restore check."""
    conn = sqlite3.connect(f"file:{Path(path)}?mode=ro", uri=True)
    try:
        counts = {row[0]: row[1] for row in
                  conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")}
        return dict(
            schema_version=_schema_version(conn),
            integrity=conn.execute("PRAGMA integrity_check").fetchone()[0],
            tasks=counts,
            audit=conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0],
        )
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Frontmatter contract
# ---------------------------------------------------------------------------

_KEY_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")


def parse_task_document(text: str) -> tuple[list[list[str]], str]:
    """Split `---\\nkey: value\\n---\\nbody` into ordered pairs and body.

    Each pair keeps the text after the colon verbatim, leading space included,
    so `render_task_document` gives back the same bytes. A line that does not
    start a key continues the previous value (YAML lists, folded text).
    """
    if not text.startswith("---\n"):
        raise FormatError("task document does not start with a frontmatter block")
    end = text.find("\n---\n", 3)
    if end == -1:
        # A closing `---` with nothing after it would come back with a newline
        # added: refuse it rather than break the byte-for-byte promise.
        raise FormatError("frontmatter block is not closed by a '---' line ending in a newline")
    pairs: list[list[str]] = []
    body = text[end + 5:]
    if end == 3:          # `---\n---\n`: an empty block, the only empty form
        return pairs, body
    for line in text[4:end].split("\n"):
        match = _KEY_LINE.match(line)
        if match:
            pairs.append([match.group(1), match.group(2)])
        elif pairs:
            pairs[-1][1] += "\n" + line
        else:
            raise FormatError(f"frontmatter line before any key: {line!r}")
    return pairs, body


def render_task_document(pairs: Iterable[Iterable[str]], body: str) -> str:
    lines = "".join(f"{key}:{rest}\n" for key, rest in pairs)
    return f"---\n{lines}---\n{body}"


def value_of(rest: Optional[str]) -> Optional[str]:
    """The value a reader means: trimmed, outer quotes removed."""
    if rest is None:
        return None
    value = rest.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        inner = value[1:-1]
        if value[0] == '"':
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return inner
        return inner
    return value


_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def _check_field(key: str, value: str) -> None:
    """What task_create and task_set accept is what parse_task_document reads back.
    Multi-line values only come in through task_import, verbatim."""
    if not isinstance(key, str) or not _KEY.match(key):
        raise FormatError(f"frontmatter key {key!r} is not a valid key")
    if "\n" in value or "\r" in value:
        raise FormatError(f"value for {key!r} spans lines; import the document instead")
    if key == "scheduled_time":
        stamp = (value_of(f" {value}") or "").strip()
        if stamp not in ("", "now") and not _STORED_CLOCK.fullmatch(stamp):
            raise FormatError(f"scheduled_time {stamp!r} is not a time from 00:00 to 23:59")


def _strip_execution_error(body: str, *, title: Optional[str],
                           approved_definition: Optional[str]) -> str:
    """Drop a generated `## Execution Error` and its tail without cutting approved text.

    With an approval snapshot, only search the generated tail after that exact
    definition. Snapshotless historical approvals have no reliable boundary, so
    retain their established behavior as far as possible by cutting the last
    error heading (the executor appends its failure after prior body content).
    """
    text = definition_text(body, title)
    if not text:
        return body
    prefix = body.find(text)
    if prefix < 0:
        return body

    if approved_definition is not None:
        tail = _after_snapshot(text, approved_definition)
        if tail is None:
            return body
        search_start = len(text) - len(tail)
        candidates = []
        consumed = search_start
        for line in tail.splitlines(keepends=True):
            if line.rstrip("\r\n") == "## Execution Error":
                candidates.append(consumed)
            consumed += len(line)
        error_start = candidates[0] if candidates else None
    else:
        error_start = None
        consumed = 0
        for line in text.splitlines(keepends=True):
            if line.rstrip("\r\n") == "## Execution Error":
                error_start = consumed
            consumed += len(line)

    if error_start is not None:
        trimmed = body[:prefix] + text[:error_start]
        if not trimmed.endswith(("\n", "\r")):
            trimmed += "\r\n" if "\r\n" in body else "\n"
        return trimmed
    return body


def _check_id(task_id: str) -> str:
    """A task id ends up as a file name on the way out: no separators, no dots
    that climb, nothing empty."""
    if (not task_id or task_id in (".", "..") or any(c in task_id for c in "/\\")
            or any(ord(c) < 32 or ord(c) == 127 for c in task_id)):
        raise FormatError(f"task id {task_id!r} cannot be a file name")
    return task_id


def _check_unique(pairs: list[list[str]]) -> None:
    seen: set[str] = set()
    for key, _ in pairs:
        if key in seen:
            raise FormatError(f"frontmatter key {key!r} appears twice")
        seen.add(key)


def _get_pair(pairs: list[list[str]], key: str) -> Optional[str]:
    for k, rest in pairs:
        if k == key:
            return rest
    return None


def _set_pair(pairs: list[list[str]], key: str, rest: str) -> None:
    for pair in pairs:
        if pair[0] == key:
            pair[1] = rest
            return
    pairs.append([key, rest])


def _drop_pair(pairs: list[list[str]], key: str) -> None:
    pairs[:] = [pair for pair in pairs if pair[0] != key]


def _field(pairs: list[list[str]], key: str) -> Optional[str]:
    return value_of(_get_pair(pairs, key))


def _csv(value: Optional[str]) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _epoch(text: str) -> float:
    """UTC instant of an ISO-8601 stamp. Unparseable stamps count as the epoch."""
    raw = text.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return 0.0


def _clock_minutes(stamp: str) -> Optional[int]:
    """Minutes since midnight, or None for anything that is not a time of the day (`24:00`)."""
    parts = stamp.split(":")
    if len(parts) < 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    return hour * 60 + minute if 0 <= hour < 24 and 0 <= minute < 60 else None


def wall_clock_instants(local: datetime, zone) -> list[datetime]:
    """Resolve a naive clock minute to UTC, including both folds of a repeated minute."""
    if zone is None:
        return [local]
    instants = {
        local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        for fold in (0, 1)
    }
    return sorted(instant for instant in instants
                  if instant.astimezone(zone).replace(tzinfo=None) == local)


def one_off_schedule_window(local: datetime, zone) -> Optional[tuple[datetime, datetime]]:
    """Inclusive eligible minutes, starting at the first valid occurrence of the time."""
    instants = wall_clock_instants(local, zone)
    if not instants:
        return None
    start = instants[0]
    return start, start + timedelta(minutes=SCHEDULE_MARGIN_MIN)


def recurring_windows(local: datetime, zone, allowed) -> list[tuple[datetime, datetime]]:
    """The recurring rule's eligible minutes around one nominal local time, as runs of
    consecutive UTC minutes (inclusive). A clock change can split one occurrence in two."""
    minute = timedelta(minutes=1)
    instants = []
    for offset in range(-SCHEDULE_MARGIN_MIN, SCHEDULE_MARGIN_MIN + 1):
        clock = local + offset * minute
        if clock.isoweekday() in allowed:
            instants.extend(wall_clock_instants(clock, zone))
    windows: list[tuple[datetime, datetime]] = []
    for instant in sorted(instants):
        if windows and instant == windows[-1][1] + minute:
            windows[-1] = (windows[-1][0], instant)
        else:
            windows.append((instant, instant))
    return windows


class _HostZone(tzinfo):
    """The host's own local zone, with its daylight-saving rules, as a tzinfo.

    A naive `astimezone()` resolves in the host zone and honours `fold`; this lets the
    same wall-clock resolution (`wall_clock_instants`) run for tasks without a stored zone."""

    def utcoffset(self, dt):
        return dt.replace(tzinfo=None).astimezone().utcoffset()

    def dst(self, dt):
        # Unknown on purpose: the scheduler only needs utcoffset()/fromutc() to place wall-clock
        # minutes. Any estimate is wrong somewhere (Europe/Dublin has negative winter DST).
        return None

    def tzname(self, dt):
        return dt.replace(tzinfo=None).astimezone().tzname()

    def fromutc(self, dt):
        return dt.replace(tzinfo=timezone.utc).astimezone().replace(tzinfo=self)


_STORED_CLOCK = re.compile(r"([01]?\d|2[0-3]):[0-5]\d")


def recurring_clock_minutes(stamp: Optional[str]) -> Optional[int]:
    """Minutes since midnight for a valid recurring clock time, else None.

    New schedules must be HH:MM (`task.schedule`, `set_recurring.sh`); a task saved earlier
    with an unpadded hour (`9:00`) is still read as 09:00 so its approval keeps working."""
    text = (stamp or "").strip()
    if not _STORED_CLOCK.fullmatch(text):
        return None
    return _clock_minutes(text)


def latest_recurring_occurrence(scheduled_time: Optional[str], weekdays: Optional[str],
                                timezone_name: Optional[str], now_epoch: float) -> Optional[float]:
    """UTC epoch at which the most recent occurrence of a recurring schedule became eligible.

    This is what tells one occurrence from the next: a run stamped at or after it already
    ran that occurrence. An occurrence is one nominal local day; its start is the earliest
    eligible minute of that day, so both passes of a repeated autumn hour belong to one
    occurrence and a window that opens before midnight belongs to the next nominal day.
    None when there is no valid clock time (a recurring task needs one) or the zone is
    unknown. Without a zone the host's local time applies, as in `scheduled_now`."""
    scheduled = recurring_clock_minutes(scheduled_time)
    if scheduled is None:
        return None
    zone_name = (timezone_name or "").strip()
    try:
        zone = ZoneInfo(zone_name) if zone_name else None
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None
    if zone is None:
        zone = _HostZone()           # resolve host wall-clock minutes with its DST rules before computing the start
    allowed = {int(part) for part in (weekdays or "").split(",") if part.strip().isdigit()} or set(range(1, 8))
    today = datetime.fromtimestamp(now_epoch, zone).date()
    best = None
    for days_ago in range(-1, 9):                     # tomorrow's window may already be open
        day = today - timedelta(days=days_ago)
        try:
            local = datetime(day.year, day.month, day.day, scheduled // 60, scheduled % 60)
        except ValueError:
            return None
        windows = recurring_windows(local, zone, allowed)
        if not windows:
            continue
        start = windows[0][0]
        start_epoch = start.timestamp()
        if start_epoch <= now_epoch and (best is None or start_epoch > best):
            best = start_epoch
    return best


def scheduled_now(scheduled_time: Optional[str], weekdays: Optional[str],
                  now: datetime, timezone_name: Optional[str] = None, *, recurring: bool = True) -> bool:
    """Whether an automatic claim may start at `now`.

    No schedule means always. `scheduled_time: now` means always. A weekday
    list uses ISO days (Monday is 1). Recurring clock times retain the legacy
    symmetric window. One-off windows begin at their nominal time.

    `timezone_name` is an IANA zone (`Europe/Madrid`). When set, weekday and
    clock are read in that zone, so a wall-clock schedule keeps its local hour
    across daylight-saving changes. An unknown zone never matches: the task
    waits instead of running at a guessed hour. Without it, host local time.
    """
    zone_name = (timezone_name or "").strip()
    if zone_name:
        try:
            now = now.astimezone(ZoneInfo(zone_name))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return False
    moment = (scheduled_time or "").strip()
    days = (weekdays or "").strip()
    if not moment and not days:
        return True
    if moment == "now":
        return True
    allowed = {part.strip() for part in days.split(",") if part.strip()}
    if not moment:
        return not allowed or str(now.isoweekday()) in allowed
    scheduled = _clock_minutes(moment)
    if scheduled is None:
        return False
    if not recurring:
        current_minute = now.replace(second=0, microsecond=0)
        current = (current_minute.astimezone(timezone.utc) if zone_name
                   else current_minute.replace(tzinfo=None))
        for days_ago in (0, 1):
            day = now.date() - timedelta(days=days_ago)
            if allowed and str(day.isoweekday()) not in allowed:
                continue
            local = datetime(day.year, day.month, day.day, scheduled // 60, scheduled % 60)
            window = one_off_schedule_window(local, now.tzinfo if zone_name else None)
            if window and window[0] <= current <= window[1]:
                return True
        return False
    if allowed and str(now.isoweekday()) not in allowed:
        return False
    current = now.hour * 60 + now.minute
    diff = current - scheduled
    if diff > 720:
        diff -= 1440
    elif diff < -720:
        diff += 1440
    return -SCHEDULE_MARGIN_MIN <= diff <= SCHEDULE_MARGIN_MIN


# What a human approves when a task is queued: the instructions and everything
# that decides what runs, where, and when. Runtime bookkeeping (run counters,
# claims, appended results) is deliberately outside it. So is the title: it is a
# label, and renaming a task is not a new approval.
MATERIAL_KEYS = (
    "object", "scope", "effect", "priority", "provider", "planet", "agent",
    "responsibility", "agent_contract", "notify_when", "origin_channel", "origin_chat_id",
    "resources", "cleanup_required", "cleanup_timeout",
    "scheduled_time", "scheduled_weekdays", "scheduled_timezone",
    # `recurring_min_interval` is no longer written or read for scheduling; it stays in the digest
    # so a legacy task keeps the approval it already has.
    "recurring", "recurring_min_interval", "recurring_max_runs",
    # What runs when the executor is local: a change here is a different command.
    "executor", "local_command", "local_timeout",
    # Concurrency contract. These five are covered only when a task declares them: a task
    # without them hashes exactly as it did before, so no standing approval changes. Absence
    # means "legacy": the task runs exclusive and unrestricted, as it always did.
    "access_policy", "subtask_policy", "execution_profile",
    "review_input_digest", "review_input_manifest",
    # The skill whose official state home the task may write to (issue #175). Optional like the
    # others: a task that does not declare it hashes as before, and one that does cannot change it
    # without a new approval.
    "state_home",
    # Issue #209: the immutable binding to a human-decision wait. Optional and never "empty means
    # undeclared": a task without it hashes as before, and an explicitly empty value is invalid.
    "continuation_policy",
)
# Optional keys whose empty value means "not declared" (a cleared state home hashes as if it never existed).
EMPTY_IS_UNDECLARED = frozenset({"state_home"})
OPTIONAL_MATERIAL_KEYS = frozenset({
    "access_policy", "subtask_policy", "execution_profile",
    "review_input_digest", "review_input_manifest", "state_home", "continuation_policy",
})

# What an approval leaves in the frontmatter. `approved_definition` is the
# snapshot: the definition text exactly as it was approved.
APPROVAL_KEYS = ("approved_digest", "approved_at", "approved_row_version", "approved_definition",
                 "approved_consent", "run_authorized_digest")
# `approved_consent: client` marks a queue entry made on the client's own tool permission (MCP, no form).
# Such a task runs without further ado only when the executor itself confines it (`run_risk` low);
# otherwise it waits for `run_authorized_digest`, the explicit authorization of this exact content.
# Approvals made before this marker existed, and by the local scripts, carry neither and keep working.
# Where the definition ends and the results begin, kept apart from the approval: it
# survives an approval being withdrawn, so the results stay separate from the instructions
# through any number of edits. The approval's own snapshot is `approved_definition`.
BOUNDARY_KEY = "definition_snapshot"
# A digest written by this contract starts with this. One without it (or none at all)
# was made by the old algorithm (title + raw body) or never made: the claim refuses it.
DIGEST_PREFIX = "v2:"
# Level-2 sections the runtime appends to the body. They are not instructions.
RUNTIME_SECTIONS = ("## Delivery", "## Subtask results", "## Execution Error", "## Result")

# The actor `task_import` records on the first event of an imported task. `_was_imported`
# reads it back: an import brings results in the body that nothing else recorded, so the two
# must agree.
IMPORT_ACTOR = "import"

_LOG = logging.getLogger("solar_state")


def definition_text(body: str, title: Optional[str] = None) -> str:
    """The editable instructions of a task, in one canonical form.

    `_body` in solar-mcp writes `\n# {title}\n\n{instructions}\n`. The `# {title}`
    line is a label, so it is dropped when it is the first line and equals the
    stored title: renaming rewrites it together with the title and leaves the
    definition as it was. Leading blank lines and trailing whitespace are removed.
    """
    text = body.lstrip("\r\n")
    if title:
        first, sep, rest = text.partition("\n")
        if sep and first.rstrip("\r") == f"# {title}":
            text = rest
        elif not sep and first.rstrip("\r") == f"# {title}":
            text = ""
    return text.lstrip("\r\n").rstrip()


def _split_runtime_blocks(text: str) -> tuple[str, str]:
    """(text without runtime blocks, the blocks). A block runs from its heading to the
    next `## ` heading or the end, so a `## Result` the author wrote does not swallow
    what follows it."""
    kept: list[str] = []
    taken: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        if line.startswith("## "):
            skipping = _is_runtime_heading(line)
        (taken if skipping else kept).append(line)
    return "".join(kept), "".join(taken)


def definition_body(body: str, title: Optional[str] = None) -> str:
    """`definition_text` without the sections the runtime appended after a run.

    The fallback when no snapshot was approved. A change that sits only under a
    runtime heading does not ask for a new approval: that is the stated limit of
    this reading, and the reason approval stores a snapshot.
    """
    return definition_text(_split_runtime_blocks(definition_text(body, title))[0])


def _is_runtime_heading(line: str) -> bool:
    return line.rstrip() in RUNTIME_SECTIONS


def _after_snapshot(text: str, snapshot: Optional[str]) -> Optional[str]:
    """What follows the snapshot in `text`, when the runtime wrote all of it.

    The boundary is the snapshot itself, so what follows is generated content when it
    is empty or starts with a runtime heading. From there on everything counts as
    generated, headings of its own included (a result may carry `## Findings`).
    """
    if snapshot is None or not text.startswith(snapshot):
        return None
    rest = text[len(snapshot):]
    if rest[:1] not in ("", "\n", "\r"):
        return None
    first = next((line for line in rest.splitlines() if line.strip()), None)
    if first is not None and not _is_runtime_heading(first):
        return None
    return rest


def runtime_tail(body: str, title: Optional[str] = None, snapshot: Optional[str] = None) -> str:
    """What the runtime appended after the definition: results, delivery, errors."""
    text = definition_text(body, title)
    rest = _after_snapshot(text, snapshot)
    if rest is None:
        # An intact snapshot can precede unstructured failure text. Search only the
        # suffix for recorded sections so authored headings stay in the definition.
        candidate = text
        if snapshot is not None and text.startswith(snapshot):
            suffix = text[len(snapshot):]
            if suffix.startswith(("\n", "\r")):
                candidate = suffix
        lines = candidate.splitlines(keepends=True)
        start = next((i for i, line in enumerate(lines) if _is_runtime_heading(line)), len(lines))
        rest = "".join(lines[start:])
    return rest.strip("\r\n")


def current_definition(body: str, title: Optional[str] = None,
                       snapshot: Optional[str] = None) -> str:
    """The definition a claim compares with the approval.

    With a snapshot the boundary is known: when the body is that text followed by
    nothing but runtime sections, the definition is the snapshot itself. Anything
    else is read as `definition_body`, which then differs from the snapshot.
    """
    if _after_snapshot(definition_text(body, title), snapshot) is not None:
        return snapshot
    return definition_body(body, title)


def material_digest(pairs: list[list[str]], body: str, *, definition: Optional[str] = None) -> str:
    """Digest of the material content of a task at one moment: the material fields and
    the definition. `definition` is given when the caller already holds it (a snapshot);
    otherwise it is read from `body` as it stands."""
    import hashlib
    material = {}
    for key in MATERIAL_KEYS:
        raw = _get_pair(pairs, key)
        if key in OPTIONAL_MATERIAL_KEYS:
            if raw is None or (key in EMPTY_IS_UNDECLARED and not value_of(raw)):
                continue          # not declared (or cleared): not part of the snapshot (see MATERIAL_KEYS)
            material[key] = _canonical_material(key, value_of(raw))
        else:
            material[key] = value_of(raw)
    if definition is None:
        definition = definition_text(body, value_of(_get_pair(pairs, "title")))
    payload = json.dumps(dict(fields=material, definition=definition), sort_keys=True,
                         ensure_ascii=False, separators=(",", ":"))
    return DIGEST_PREFIX + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def current_digest(pairs: list[list[str]], body: str) -> str:
    """Digest of the task as a claim reads it now (snapshot if one was approved)."""
    title = value_of(_get_pair(pairs, "title"))
    snapshot = value_of(_get_pair(pairs, "approved_definition"))
    return material_digest(pairs, body, definition=current_definition(body, title, snapshot))


def task_digest(status: str, pairs: list[list[str]], body: str) -> str:
    """The digest a reader should compare: what approving would record for a task still
    being prepared, what a claim would compute for one that was approved."""
    if status in ("draft", "planned"):
        return material_digest(pairs, body)
    return current_digest(pairs, body)


def approval_state(pairs: list[list[str]], body: str) -> Optional[str]:
    """None when the stored approval covers this content, else why not:
    `absent` (no digest), `legacy` (made by the old algorithm), `mismatch`."""
    stored = value_of(_get_pair(pairs, "approved_digest"))
    if not stored:
        return "absent"
    if not stored.startswith(DIGEST_PREFIX):
        return "legacy"
    return None if stored == current_digest(pairs, body) else "mismatch"


def authorization_readiness(task_id: str, task: Optional[dict],
                            expected_row_version: Optional[int] = None) -> dict:
    """Read-only facts shared by discovery, pre-confirmation and the final transaction."""
    result = dict(task_id=task_id, status=None, row_version=None, content_approval="absent",
                  execution_authorization="not_available", next_operation=None,
                  ready=False, code="task_not_found", message=f"no task {task_id}")
    if task is None:
        return result
    pairs = task["frontmatter"]
    if isinstance(pairs, str):
        pairs = json.loads(pairs)
    status, version = task["status"], task["row_version"]
    approval = approval_state(pairs, task["body"]) or "valid"
    required = needs_run_authorization(pairs)
    execution = ("required" if required else "satisfied") if status == "queued" and approval == "valid" else "not_available"
    result.update(status=status, row_version=version, content_approval=approval,
                  execution_authorization=execution, risk=run_risk(pairs))
    operation = None
    if status in ("draft", "planned"):
        operation = "task.approve"
    elif status == "error" and approval == "valid":
        operation = "task.requeue"
    elif status == "error" or (status == "queued" and approval != "valid"):
        operation = "task.return_to_draft"
    elif status == "queued" and required:
        operation = "task.authorize_run"
    if operation:
        result["next_operation"] = dict(tool="solar_execute", arguments=dict(
            operation=operation, arguments=dict(task_id=task_id, expected_row_version=version)))
    if expected_row_version is not None and version != expected_row_version:
        result.update(code="task_changed", message=f"{task_id} changed; read its current version",
                      next_operation=dict(tool="solar_search", arguments=dict(
                          scope="tasks", task_id=task_id, view="detail")))
    elif status != "queued":
        result.update(code="task_state_refused", message=f"{task_id} is {status}: only a queued task is authorized to run")
    elif approval != "valid":
        result.update(code="task_state_refused", message=f"{task_id}: content approval is {approval}; return to draft and approve it again")
    else:
        message = "The stored task can be authorized." if required else "Execution consent is already satisfied; nothing to authorize."
        result.update(ready=True, code="ready", message=message)
    return result


def task_context(task: dict, *, fresh_definition: bool = False) -> dict:
    """Canonical instructions and conservative generated context, never new authority.

    A known snapshot gives an exact boundary. An imported/changed boundary is not
    guessed away: retain the whole body as context and flag that uncertainty.
    """
    pairs, body = task["frontmatter"], task["body"] or ""
    title = _field(pairs, "title")
    snapshot = _boundary(pairs)
    text = definition_text(body, title)
    known = _after_snapshot(text, snapshot) is not None
    if fresh_definition and task["status"] in ("draft", "planned") and snapshot is None:
        return dict(instructions=text, context="", boundary="definition")
    if task["status"] in ("draft", "planned") and snapshot is None:
        # A new definition may legitimately contain examples named ## Result.
        definition = text
    else:
        definition = current_definition(body, title, snapshot)
    return dict(instructions=definition, context=(runtime_tail(body, title, snapshot) if known else text),
                boundary="snapshot" if known else "ambiguous")


def _definition_head(body: str, title: Optional[str] = None) -> str:
    """The definition up to the first runtime heading: where results begin when nothing
    recorded the boundary (an import, or a task that ran before it was recorded)."""
    lines = definition_text(body, title).splitlines(keepends=True)
    stop = next((i for i, line in enumerate(lines) if _is_runtime_heading(line)), len(lines))
    return definition_text("".join(lines[:stop]))


def _record_boundary(pairs: list[list[str]], body: str) -> Optional[str]:
    """Write the boundary before an approval is withdrawn or recreated, so the results
    already in the body keep their place apart from the instructions. Returns the stored
    value when it wrote one (the caller that moves the task persists it), else None."""
    if _get_pair(pairs, BOUNDARY_KEY) is not None or _get_pair(pairs, "approved_definition") is not None:
        return None
    value = json.dumps(_definition_head(body, value_of(_get_pair(pairs, "title"))))
    _set_pair(pairs, BOUNDARY_KEY, " " + value)
    return value


def _was_imported(conn, task_id: str) -> bool:
    row = conn.execute("SELECT actor FROM task_events WHERE task_id = ? ORDER BY seq LIMIT 1",
                       (task_id,)).fetchone()
    return row is not None and row[0] == IMPORT_ACTOR


def _boundary(pairs: list[list[str]]) -> Optional[str]:
    """The definition text this body is known to begin with, if the system recorded it."""
    for key in (BOUNDARY_KEY, "approved_definition"):
        if _get_pair(pairs, key) is not None:
            return value_of(_get_pair(pairs, key))
    return None


def _has_run(conn, task_id: str) -> bool:
    return conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND to_status = 'active' "
                        "LIMIT 1", (task_id,)).fetchone() is not None


def _approval_fields(conn, task_id: str, pairs: list[list[str]], body: str,
                     row_version: int) -> dict:
    """What approving writes. The snapshot is the definition as it stands; a task that
    already ran carries runtime sections in its body, which are not part of it."""
    validate_material(pairs)
    title = value_of(_get_pair(pairs, "title"))
    text = definition_text(body, title)
    known = _boundary(pairs)
    if known is not None and _after_snapshot(text, known) is not None:
        snapshot = known                    # the results already in the body are not instructions
    elif _has_run(conn, task_id) or _was_imported(conn, task_id):
        snapshot = _definition_head(body, title)       # what the body already holds is results
    else:
        snapshot = text
    return {
        "approved_digest": json.dumps(material_digest(pairs, body, definition=snapshot)),
        "approved_at": json.dumps(_now()),
        "approved_row_version": str(row_version),
        "approved_definition": json.dumps(snapshot),
        BOUNDARY_KEY: json.dumps(snapshot),
    }


def _audit(conn, event: str, **row) -> None:
    row = dict(event=event, ts=_now(), **row)
    conn.execute("INSERT INTO audit (ts, event, router_id, row) VALUES (?, ?, ?, ?)",
                 (row["ts"], event, None, json.dumps(row, ensure_ascii=True)))


def _approval_gate(conn, task_id: str, row_version: int, pairs: list[list[str]],
                   body: str, *, record: bool = True) -> Optional[str]:
    """The claim's check, inside its transaction. None: the approval covers what is
    stored. Otherwise the reason, recorded once per version of the row in `audit`
    (a worker polls every minute) and logged every time."""
    reason = approval_state(pairs, body)
    if reason is None or not record:
        return reason
    _LOG.warning("approval_digest_mismatch task=%s reason=%s row_version=%s",
                 task_id, reason, row_version)
    seen = conn.execute(
        "SELECT 1 FROM audit WHERE event = 'approval_digest_mismatch' "
        "AND json_extract(row, '$.task_id') = ? AND json_extract(row, '$.row_version') = ? "
        "AND json_extract(row, '$.reason') = ? LIMIT 1", (task_id, row_version, reason)).fetchone()
    if not seen:
        _audit(conn, "approval_digest_mismatch", task_id=task_id, reason=reason,
               row_version=row_version)
    return reason


def _recurring_ready(pairs: list[list[str]], now_epoch: float) -> Optional[str]:
    """None when a recurring task may start now; otherwise why it may not.

    A recurring task needs a schedule (a clock time): its occurrences are what tells a new
    run from a repeat. `recurring_last_run` at or after the latest occurrence means that
    occurrence already ran. A legacy `recurring_min_interval` in the file is not read."""
    if str(_field(pairs, "recurring") or "").lower() != "true":
        return None
    occurrence = latest_recurring_occurrence(
        _field(pairs, "scheduled_time"), _field(pairs, "scheduled_weekdays"),
        _field(pairs, "scheduled_timezone"), now_epoch)
    if occurrence is None:
        if recurring_clock_minutes(_field(pairs, "scheduled_time")) is None:
            return "recurring_without_schedule"
        return None                                   # unknown zone: `scheduled_now` holds it
    last = _field(pairs, "recurring_last_run")
    if last and _epoch(last) >= occurrence:
        return "occurrence_already_ran"
    return None


def _blocked(conn: sqlite3.Connection, pairs: list[list[str]]) -> bool:
    """True when a named dependency is still running. A missing id is finished."""
    for dep in _csv(_field(pairs, "blocked_by_task_ids")):
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (dep,)).fetchone()
        if row is not None and row[0] not in TERMINAL_STATUSES:
            return True
    return False


# An authorization kept for audit after its occurrence closed. The prefix cannot be a
# live template key: those match `_SLUG_RE` (`retired.1.area` is a legal key).
_RETIRED_AUTHORIZATION_PREFIX = "#retired."


def _subtask_manifest(pairs: list[list[str]]) -> list[tuple[str, str]]:
    """Active batch as (key, child id). Empty when this occurrence has no batch yet."""
    found = []
    for chunk in _csv(_field(pairs, "subtask_ids")):
        key, sep, task_id = chunk.partition("=")
        key, task_id = key.strip(), task_id.strip()
        if sep and key and task_id:
            found.append((key, task_id))
    return found


def _batch_open(pairs: list[list[str]]) -> bool:
    """True when a batch was materialized and this occurrence has not closed it."""
    return bool(_subtask_manifest(pairs))


def _synthesis_started(pairs: list[list[str]]) -> bool:
    return bool((_field(pairs, "subtask_synthesis_started") or "").strip())


def _open_batch_continuation(pairs: list[list[str]]) -> bool:
    """The occurrence already started and still owes synthesis. Scheduling does not apply."""
    return _batch_open(pairs) and not _synthesis_started(pairs)


def _authorization_retired(child_key: str) -> bool:
    return (child_key or "").startswith(_RETIRED_AUTHORIZATION_PREFIX)


def _retired_authorization_key(run_count: int, key: str) -> str:
    return f"{_RETIRED_AUTHORIZATION_PREFIX}{run_count}.{key}"


def _active_authorizations(conn, parent_id: str) -> dict:
    """Live provenance for the current batch. Retired rows stay for audit and do not count."""
    return {row["child_key"]: row for row in conn.execute(
        "SELECT * FROM task_authorizations WHERE parent_id = ?", (parent_id,))
            if not _authorization_retired(row["child_key"])}


def _without_subtask_results(body: str) -> str:
    """Drop `## Subtask results` and the headings a child wrote inside it.

    The block runs until the next runtime section (`## Delivery`, `## Execution Error`,
    `## Result`) or the end of the body. A nested `## Hallazgos` is part of the
    results; leaving it would change the approved definition of the next occurrence.
    """
    kept: list[str] = []
    skipping = False
    for line in body.splitlines(keepends=True):
        if line.startswith("## "):
            if line.rstrip("\r\n") == "## Subtask results":
                skipping = True
                continue
            if skipping and _is_runtime_heading(line):
                skipping = False
        if not skipping:
            kept.append(line)
    return "".join(kept)


def _retire_subtask_batch(conn, task_id: str, pairs: list[list[str]], run_count: int) -> None:
    """Close the batch that just finished so the next occurrence cannot reuse it.

    Historical `task_links` and the authorization rows stay. The active key is renamed
    so the next batch can use the same template key. The saved plan is dropped: it is
    immutable only for the occurrence that declared it."""
    active = _active_authorizations(conn, task_id)
    plan = conn.execute("SELECT 1 FROM subtask_plans WHERE parent_id = ?", (task_id,)).fetchone()
    if not _batch_open(pairs) and not active and not plan and not _synthesis_started(pairs):
        return
    retired = []
    for key, row in active.items():
        conn.execute("UPDATE task_authorizations SET child_key = ? WHERE task_id = ?",
                     (_retired_authorization_key(run_count, key), row["task_id"]))
        retired.append(dict(key=key, id=row["task_id"]))
    conn.execute("DELETE FROM subtask_plans WHERE parent_id = ?", (task_id,))
    _audit(conn, "subtask_batch_closed", task_id=task_id, run_count=run_count, children=retired)


NOTIFY_RUN_KEYS = ("notify_delivered", "notify_delivered_run", "notify_status", "notify_error",
                   "notify_attempted_at", "failure_code")


def _move(conn: sqlite3.Connection, task_id: str, to_status: str, actor: Optional[str],
          *, rewrite_body: Optional[Callable[[str], str]] = None,
          fields: Optional[dict] = None, drop: Iterable[str] = (),
          extra: Optional[dict] = None, handoff: bool = False,
          continuation_admitted: bool = False) -> str:
    """One allowed transition. The caller already holds the transaction.

    Becoming active takes a reservation (and is refused when it does not fit); leaving
    `active` marks an attached execution ending until its groups are proved gone.
    Unattached claims return immediately. No path changes the status around this."""
    row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                       (task_id,)).fetchone()
    if row is None:
        raise TransitionRefused(f"no task {task_id}")
    current = row["status"]
    if not conn.execute("SELECT 1 FROM transitions WHERE from_status = ? AND to_status = ?",
                        (current, to_status)).fetchone():
        raise TransitionRefused(f"{current} -> {to_status} is not an allowed transition")
    pairs = json.loads(row["frontmatter"])
    body = rewrite_body(row["body"]) if rewrite_body is not None else row["body"]
    if to_status == "queued" and current != "active":
        blocked = _continuation_reason(conn, task_id, current, pairs, body, stage="queue")
        if blocked:
            raise ContinuationError(blocked)
        member = conn.execute("SELECT 1 FROM continuations WHERE task_id = ?", (task_id,)).fetchone()
        if member and current in ("draft", "planned") and not (fields or {}).get("approved_digest"):
            raise ContinuationError("continuation_requires_approval", "use task_approve to queue this task")
    if to_status == "active" and current != "active" and not continuation_admitted:
        # Every way into `active` for a bound task goes through the claim that consumed its decision.
        if conn.execute("SELECT 1 FROM continuations WHERE task_id = ?", (task_id,)).fetchone() or \
                _get_pair(pairs, "continuation_policy") is not None:
            raise ContinuationError("continuation_requires_claim", f"{task_id} cannot start: use a claim")
    if to_status == "active" and current != "active":
        if not continuation_admitted and _task_input_pending(conn, task_id):
            raise TransitionRefused("task is awaiting an answer to its information question")
        # Each run notifies on its own: what the previous run's notice recorded must not silence this one.
        for key in NOTIFY_RUN_KEYS:
            _drop_pair(pairs, key)
        _set_pair(pairs, "notify_run", f" {uuid.uuid4().hex}")      # the run a notice belongs to
    for key in drop:
        _drop_pair(pairs, key)
    for key, value in (fields or {}).items():
        _check_field(key, str(value))
        _set_pair(pairs, key, f" {value}" if value != "" else "")
    _set_pair(pairs, "status", f" {to_status}")
    if to_status == "active" and current != "active":
        _reserve(conn, task_id, pairs, (extra or {}).get("claimed_by") or actor, handoff=handoff)
    elif current == "active" and to_status != "active":
        reserved = conn.execute("SELECT token, owner_pid FROM execution_reservations WHERE task_id = ?",
                                (task_id,)).fetchone()
        if reserved is not None and (reserved["owner_pid"] is not None or conn.execute(
                "SELECT 1 FROM execution_groups WHERE token = ?", (reserved["token"],)).fetchone()):
            conn.execute("INSERT INTO execution_lifecycle (token, ending_at) VALUES (?, ?) "
                         "ON CONFLICT(token) DO UPDATE SET ending_at = excluded.ending_at",
                         (reserved["token"], _now()))
        else:  # No executor ever attached: hook refusal / failed start has nothing to drain.
            conn.execute("DELETE FROM execution_reservations WHERE task_id = ?", (task_id,))
    _write_task(conn, task_id, to_status, pairs, body, insert=False, extra=extra)
    conn.execute("INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                 "VALUES (?, ?, ?, ?, ?)", (task_id, _now(), current, to_status, actor))
    return current


def _check_version(task_id: str, current: int, expected: Optional[int]) -> None:
    if expected is not None and current != expected:
        raise TaskChanged(f"{task_id} changed (row_version {current}, caller read {expected}); read it again")


def _projection(pairs: list[list[str]]) -> dict[str, Any]:
    cols: dict[str, Any] = {key: value_of(_get_pair(pairs, key)) for key in COLUMN_KEYS}
    cols["recurring"] = 1 if str(cols["recurring"] or "").lower() == "true" else 0
    return cols


def _write_task(conn, task_id: str, status: str, pairs, body: str, *, insert: bool,
                extra: Optional[dict] = None, imported: Optional[dict] = None) -> None:
    cols = _projection(pairs)
    for name, value in (extra or {}).items():
        if name not in TRANSITION_COLUMNS:
            raise StateError(f"{name} is not a column a transition may set")
        cols[name] = value
    for name, value in (imported or {}).items():
        if name not in IMPORT_COLUMNS:
            raise StateError(f"{name} is not a column an import may set")
        cols[name] = value
    cols["status"] = status
    cols["frontmatter"] = json.dumps(pairs, ensure_ascii=False)
    cols["body"] = body
    if insert:
        cols["id"] = task_id
        names = ", ".join(cols)
        marks = ", ".join("?" for _ in cols)
        conn.execute(f"INSERT INTO tasks ({names}) VALUES ({marks})", list(cols.values()))
    else:
        if status != "queued":
            # A wait only describes a queued task: whatever path takes it out of the queue
            # (cancel, back to draft, archive, ...) ends it, so its clock cannot outlive it.
            conn.execute("DELETE FROM claim_waits WHERE task_id = ?", (task_id,))
        # A question cannot survive retirement or replacement of its approved definition.
        conn.execute(
            "UPDATE task_input_questions SET closed_at = ? WHERE task_id = ? "
            "AND answer IS NULL AND closed_at IS NULL "
            "AND (? != 'queued' OR approval_version IS NOT ?)",
            (_now(), task_id, status, _field(pairs, "approved_row_version")))
        sets = ", ".join(f"{name} = ?" for name in cols)
        conn.execute(f"UPDATE tasks SET {sets}, row_version = row_version + 1 WHERE id = ?",
                     [*cols.values(), task_id])


def _register_stream(conn, mandate: str, stream: str) -> None:
    conn.execute("INSERT OR IGNORE INTO delegation_streams (mandate, stream) VALUES (?, ?)",
                 (mandate, stream))


def _task_dict(row: sqlite3.Row) -> dict:
    data = dict(row)
    data["frontmatter"] = json.loads(data["frontmatter"])
    return data


# ---------------------------------------------------------------------------
# Concurrency contract: access declarations, execution policy, reservations
# ---------------------------------------------------------------------------

_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
ACCESS_MODES = ("read", "write")
_ACCESS_KEYS = frozenset({"version", "mode", "scopes", "resources"})
_SUBTASK_KEYS = frozenset({"version", "max_children", "providers", "templates", "object",
                           "scope", "effect", "max_access"})
_TEMPLATE_KEYS = frozenset({"key", "title", "instructions", "inputs"})
_POLICY_KEYS = frozenset({"schema_version", "revision", "global_capacity", "provider_capacity",
                          "exclusive_wait_seconds", "enabled_reader_profiles"})
POLICY_SCHEMA_VERSION = 1
SUBTASK_MAX_CHILDREN = 5


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _load_json_object(raw: Any, what: str) -> dict:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        raise FormatError(f"{what} must be a JSON object")
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise FormatError(f"{what} is not valid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise FormatError(f"{what} must be a JSON object")
    return value


def _closed(value: dict, allowed: frozenset, what: str) -> None:
    extra = sorted(set(value) - allowed)
    if extra:
        raise FormatError(f"{what} has unknown keys: {', '.join(extra)}")


def _slug_list(value: Any, what: str, *, maximum: int, minimum: int = 0) -> list[str]:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise FormatError(f"{what} must be a list of {minimum} to {maximum} names")
    for item in value:
        if not isinstance(item, str) or not _SLUG_RE.match(item):
            raise FormatError(f"{what}: {item!r} is not a valid name")
    return sorted(set(value))


def parse_access_policy(raw: Any) -> Optional[dict]:
    """The access a task declares, validated and in canonical form.

    None: nothing declared. That is the legacy task, and it runs exclusive. A value that
    is declared and wrong raises `FormatError`: it is never read as "no access" or as a
    reader. Scopes are absolute paths, normalized lexically (symlinks are resolved again
    at claim time, so an alias made later is still the same scope).
    """
    if raw is None:
        return None
    data = _load_json_object(raw, "access_policy")
    _closed(data, _ACCESS_KEYS, "access_policy")
    if data.get("version") != 1 or not _is_int(data.get("version")):
        raise FormatError("access_policy.version must be 1")
    mode = data.get("mode")
    if mode not in ACCESS_MODES:
        raise FormatError(f"access_policy.mode must be one of {', '.join(ACCESS_MODES)}")
    scopes = data.get("scopes", [])
    if not isinstance(scopes, list) or len(scopes) > 32:
        raise FormatError("access_policy.scopes must be a list of at most 32 paths")
    clean = set()
    for item in scopes:
        if not isinstance(item, str) or not item.startswith("/") or "\x00" in item:
            raise FormatError(f"access_policy scope {item!r} must be an absolute path")
        clean.add(posixpath.normpath(item))
    if mode == "write" and not clean:
        raise FormatError("access_policy: a writer must name at least one scope")
    resources = _slug_list(data.get("resources", []), "access_policy.resources", maximum=32)
    return dict(version=1, mode=mode, scopes=sorted(clean), resources=resources)


def parse_subtask_policy(raw: Any) -> Optional[dict]:
    """The bounded subtask policy a parent's approval carries, in canonical form.

    None when not declared: a parent without it authorizes no new children. A worker
    that materializes children enforces it; this function only fixes its shape."""
    if raw is None:
        return None
    data = _load_json_object(raw, "subtask_policy")
    _closed(data, _SUBTASK_KEYS, "subtask_policy")
    if data.get("version") not in (1, 2) or not _is_int(data.get("version")):
        raise FormatError("subtask_policy.version must be 1 or 2")
    count = data.get("max_children")
    if not _is_int(count) or not 1 <= count <= SUBTASK_MAX_CHILDREN:
        raise FormatError(f"subtask_policy.max_children must be 1 to {SUBTASK_MAX_CHILDREN}")
    providers = _slug_list(data.get("providers"), "subtask_policy.providers", maximum=8, minimum=1)
    templates = data.get("templates")
    if not isinstance(templates, list) or not 1 <= len(templates) <= count:
        raise FormatError("subtask_policy.templates must list 1 to max_children templates")
    seen: set[str] = set()
    cleaned = []
    for template in templates:
        if not isinstance(template, dict):
            raise FormatError("subtask_policy.templates entries must be objects")
        _closed(template, _TEMPLATE_KEYS, "subtask_policy template")
        key = template.get("key")
        if not isinstance(key, str) or not _SLUG_RE.match(key) or key in seen:
            raise FormatError(f"subtask_policy template key {key!r} is invalid or repeated")
        seen.add(key)
        for name in ("title", "instructions"):
            if not isinstance(template.get(name), str) or not template[name].strip():
                raise FormatError(f"subtask_policy template {key}: {name} is required")
        inputs = template.get("inputs", [])
        if (not isinstance(inputs, list) or len(inputs) > 32
                or any(not isinstance(i, str) or not _HEX64_RE.match(i) for i in inputs)):
            raise FormatError(f"subtask_policy template {key}: inputs are sha256 digests")
        cleaned.append(dict(key=key, title=template["title"], instructions=template["instructions"],
                            inputs=sorted(set(inputs))))
    scope = {}
    for name in ("object", "scope", "effect"):
        value = data.get(name)
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            raise FormatError(f"subtask_policy.{name} is required (at most 500 characters)")
        scope[name] = value
    access = parse_access_policy(data.get("max_access"))
    if access is None:
        raise FormatError("subtask_policy.max_access is required")
    if data["version"] == 2 and (access["mode"] != "write" or any(t["inputs"] for t in cleaned)):
        raise FormatError("subtask_policy v2 requires write access and templates without review inputs")
    if data["version"] == 2:
        providers = sorted({name.lower() for name in providers})
    return dict(version=data["version"], max_children=count, providers=providers,
                templates=sorted(cleaned, key=lambda t: t["key"]), max_access=access, **scope)


def canonical_policy_text(key: str, raw: Any) -> str:
    """The one stored spelling of `access_policy` / `subtask_policy` (raises when invalid)."""
    parser = {"access_policy": parse_access_policy,
              "continuation_policy": parse_continuation_policy}.get(key, parse_subtask_policy)
    parsed = parser(raw)
    if parsed is None:
        raise FormatError(f"{key} is empty")
    return _canonical_json(parsed)


def _canonical_material(key: str, value: Optional[str]) -> Optional[str]:
    """What the digest holds for an optional key: the policies in canonical JSON. A value
    that does not validate is hashed as written; approval and claim refuse it separately."""
    if key in ("access_policy", "subtask_policy", "continuation_policy") and value is not None:
        try:
            return canonical_policy_text(key, value)
        except FormatError:
            return value
    return value


def validate_material(pairs: list[list[str]]) -> None:
    """Refuse an approval whose new material keys do not validate."""
    for key in ("access_policy", "subtask_policy", "continuation_policy"):
        raw = _get_pair(pairs, key)
        if raw is not None:
            canonical_policy_text(key, value_of(raw))
    profile = _get_pair(pairs, "execution_profile")
    if profile is not None and not _SLUG_RE.match(value_of(profile) or ""):
        raise FormatError("execution_profile must be a profile name")
    digest = _get_pair(pairs, "review_input_digest")
    if digest is not None and not _HEX64_RE.match(value_of(digest) or ""):
        raise FormatError("review_input_digest must be a sha256 digest")
    manifest = _get_pair(pairs, "review_input_manifest")
    if manifest is not None and not (value_of(manifest) or "").strip():
        raise FormatError("review_input_manifest must reference the manifest")


# -- execution policy (the applied configuration) ---------------------------------

def config_path(root=None) -> Path:
    """The readable proposal. Editing it activates nothing: only an applied revision counts."""
    return _root(root) / "async-tasks" / "config" / "async-execution.json"


def validate_policy_document(doc: Any, current_revision: int) -> dict:
    """A proposal, checked in full and returned in canonical form. Raises `PolicyInvalid`."""
    if not isinstance(doc, dict):
        raise PolicyInvalid("the configuration must be a JSON object")
    extra = sorted(set(doc) - _POLICY_KEYS)
    if extra:
        raise PolicyInvalid(f"unknown keys: {', '.join(extra)}")
    if doc.get("schema_version") != POLICY_SCHEMA_VERSION or not _is_int(doc.get("schema_version")):
        raise PolicyInvalid(f"schema_version must be {POLICY_SCHEMA_VERSION}")
    revision = doc.get("revision")
    if not _is_int(revision) or revision <= current_revision:
        raise PolicyInvalid(f"revision must be an integer above the applied revision {current_revision}")
    cap = doc.get("global_capacity")
    if not _is_int(cap) or not 1 <= cap <= CAPACITY_MAX:
        raise PolicyInvalid(f"global_capacity must be an integer from 1 to {CAPACITY_MAX}")
    providers = doc.get("provider_capacity", {})
    if not isinstance(providers, dict):
        raise PolicyInvalid("provider_capacity must map a provider to a positive integer")
    lowered: dict[str, int] = {}
    for name, limit in providers.items():
        if not isinstance(name, str) or not _SLUG_RE.match(name):
            raise PolicyInvalid(f"provider_capacity: {name!r} is not a provider name")
        if not _is_int(limit) or not 1 <= limit <= CAPACITY_MAX:
            raise PolicyInvalid(f"provider_capacity.{name} must be an integer from 1 to {CAPACITY_MAX}")
        # A task's provider is compared in lowercase: a limit kept as "Codex" would never apply.
        if name.lower() in lowered:
            raise PolicyInvalid(f"provider_capacity names {name.lower()!r} twice")
        lowered[name.lower()] = limit
    wait = doc.get("exclusive_wait_seconds", 60)
    if not _is_int(wait) or not 1 <= wait <= 86400:
        raise PolicyInvalid("exclusive_wait_seconds must be an integer from 1 to 86400")
    try:
        profiles = _slug_list(doc.get("enabled_reader_profiles", []), "enabled_reader_profiles",
                              maximum=16)
    except FormatError as exc:
        raise PolicyInvalid(str(exc)) from None
    return dict(schema_version=POLICY_SCHEMA_VERSION, revision=revision, global_capacity=cap,
                provider_capacity={k: lowered[k] for k in sorted(lowered)},
                exclusive_wait_seconds=wait, enabled_reader_profiles=profiles)


def policy_digest(doc: dict) -> str:
    """sha256 of the canonical document: what an approval of an apply is bound to."""
    return hashlib.sha256(_canonical_json(doc).encode("utf-8")).hexdigest()


def read_proposal(root=None) -> dict:
    """The proposal file as found: `{present, document, error}`. Never raises."""
    path = config_path(root)
    if not path.is_file():
        return dict(present=False, document=None, error=None, path=str(path))
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return dict(present=True, document=None, error=f"unreadable: {exc}", path=str(path))
    return dict(present=True, document=document, error=None, path=str(path))


def write_proposal(document: dict, root=None) -> Path:
    path = config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def _policy_row(conn) -> dict:
    row = conn.execute("SELECT * FROM async_policy WHERE id = 1").fetchone()
    if row is None:
        raise StateUnavailable("the execution policy row is missing: the schema migration is incomplete")
    data = dict(row)
    data["provider_capacity"] = json.loads(data["provider_capacity"])
    data["enabled_reader_profiles"] = json.loads(data["enabled_reader_profiles"])
    return data


# -- maintenance barrier ------------------------------------------------------------

def maintenance_path(root=None) -> Path:
    return _root(root) / MAINTENANCE_NAME


def maintenance_state(root=None) -> Optional[dict]:
    """The barrier an update holds, or None. It lives outside the schema, under the control
    of the client. An unreadable file counts as a barrier: claims fail closed."""
    path = maintenance_path(root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(unreadable=True)
    return data if isinstance(data, dict) else dict(unreadable=True)


# -- holds left by a cleanup that could not be proved ---------------------------------

def _legacy_cleanup_holds(root=None) -> list[dict]:
    """Read the pre-v7 file only during cutover. Unreadable exclusions import as an
    exclusive hold; normal claims and supervisors never read this legacy file."""
    path = _root(root) / CLEANUP_HOLDS_NAME
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        holds = data["holds"]
        if not isinstance(holds, list) or any(not isinstance(h, dict) for h in holds):
            raise ValueError("holds is not a list of objects")
        ids = [str(h.get("task_id") or "?") for h in holds]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate cleanup hold identities")
    except (OSError, ValueError, KeyError, TypeError):
        return [dict(task_id="?", access_class="exclusive", provider="", scopes=[], resources=[],
                     unreadable=True)]
    return [h for h in holds if isinstance(h, dict)]


def _cleanup_holds_read(conn) -> list[dict]:
    holds = []
    for row in conn.execute("SELECT payload FROM execution_cleanup_holds ORDER BY task_id"):
        try:
            value = json.loads(row[0])
            if not isinstance(value, dict):
                raise ValueError("hold is not an object")
        except (ValueError, TypeError):
            value = dict(task_id="?", access_class="exclusive", unreadable=True)
        holds.append(value)
    return holds


def cleanup_holds(root=None) -> list[dict]:
    """Durable cleanup exclusions. Claims read these in their own database transaction."""
    with read_session(root) as store:
        return _cleanup_holds_read(store.conn)


def cleanup_holds_write(root, holds: list[dict]) -> None:
    """Replace the supervisor's cleanup exclusions atomically, through solar-state."""
    with session(root) as store:
        with _transaction(store.conn) as conn:
            conn.execute("DELETE FROM execution_cleanup_holds")
            for hold in holds:
                conn.execute("INSERT INTO execution_cleanup_holds VALUES (?, ?)",
                             (str(hold.get("task_id") or "?"), json.dumps(hold, sort_keys=True)))


# -- what a task asks for, what the others hold --------------------------------------

class _Access:
    """A task's claim on the machine: exclusive, or declared scopes and resources."""

    def __init__(self, *, exclusive: bool, scopes=(), resources=(), provider: str = "",
                 invalid: Optional[str] = None, task_id: Optional[str] = None,
                 token: Optional[str] = None):
        self.exclusive = exclusive
        self.scopes = list(scopes)            # [(resolved path, mode)]
        self.resources = frozenset(resources)
        self.provider = provider
        self.invalid = invalid
        self.task_id = task_id
        self.token = token


def _resolve_scope(path: str) -> str:
    return os.path.realpath(path).casefold()


def _overlaps(left: str, right: str) -> bool:
    if left == right:
        return True
    a, b = left.rstrip("/") + "/", right.rstrip("/") + "/"
    return a.startswith(b) or b.startswith(a)


# Profiles whose confinement has a verified implementation, per provider. Naming a profile in the
# applied policy is not enough to run next to other tasks: the executor must really enforce it.
# Router constructors enforce each profile and fail closed on unknown host policy.
# This registry neither enables it nor attests a host; enabled_reader_profiles starts empty.
# `ask_readonly_v1` is the exception to "enforces": the client is only asked for its read-only mode
# (see run_risk). It is verified for all four clients, so listing it in enabled_reader_profiles is the whole
# switch for questions to share places (global and per-provider limits apply); until it is listed, a question
# runs alone. Global capacity 1, or removing it from the list, is the way back for new starts. Mixed providers
# share places. Nothing here enforces own content or confines the client: external content goes through review.
_REVIEW_PROFILE = "text_only_review_v1"
VERIFIED_PROFILES: dict[str, frozenset] = {_REVIEW_PROFILE: frozenset({"claude"}),
    "repository_readonly_v1": frozenset({"claude", "codex", "agent", "agy"}),
    "ask_readonly_v1": frozenset({"claude", "codex", "agent", "agy"})}


def _access_of(pairs: list[list[str]], task_id: Optional[str] = None,
               profiles: Iterable[str] = ()) -> _Access:
    """What the task asks for. A declaration alone never makes a task concurrent: the providers
    still run with their own permissions, so the declaration is trusted only for an
    `execution_profile` that the applied policy lists in `enabled_reader_profiles` (it starts empty)
    AND that `VERIFIED_PROFILES` lists the provider for it (runtime preflight also gates launches).
    Any other task, declared or not, keeps running alone."""
    provider = (_field(pairs, "provider") or "").strip().lower()
    resources = set(_csv(_field(pairs, "resources")))
    raw = _get_pair(pairs, "access_policy")
    if raw is None:
        return _Access(exclusive=True, resources=resources, provider=provider, task_id=task_id)
    try:
        policy = parse_access_policy(value_of(raw))
    except FormatError as exc:
        return _Access(exclusive=True, resources=resources, provider=provider,
                       invalid=str(exc), task_id=task_id)
    resources |= set(policy["resources"])
    profile = (_field(pairs, "execution_profile") or "").strip()
    if (not profile or profile not in set(profiles)
            or provider not in VERIFIED_PROFILES.get(profile, frozenset())):
        return _Access(exclusive=True, resources=resources, provider=provider, task_id=task_id)
    scopes = [(_resolve_scope(path), policy["mode"]) for path in policy["scopes"]]
    return _Access(exclusive=False, scopes=scopes, resources=resources, provider=provider,
                   task_id=task_id)


def _occupancy(conn, ignore_task: Optional[str] = None) -> list[_Access]:
    """Everything that holds a place right now: the reservations, and any active task
    that has none (it predates them), which counts as exclusive."""
    held = []
    for row in conn.execute("SELECT token, task_id, provider, access_class FROM execution_reservations"):
        if row["task_id"] == ignore_task:
            continue
        scopes = [(_resolve_scope(r[0]), r[1]) for r in conn.execute(
            "SELECT path, mode FROM reservation_scopes WHERE token = ?", (row["token"],))]
        resources = [r[0] for r in conn.execute(
            "SELECT name FROM reservation_resources WHERE token = ?", (row["token"],))]
        held.append(_Access(exclusive=row["access_class"] == "exclusive", scopes=scopes,
                            resources=resources, provider=row["provider"],
                            task_id=row["task_id"], token=row["token"]))
    for row in conn.execute("SELECT id, frontmatter FROM tasks WHERE status = 'active' "
                            "AND id NOT IN (SELECT task_id FROM execution_reservations)"):
        if row["id"] != ignore_task:
            held.append(_Access(exclusive=True, task_id=row["id"],
                                provider=(_field(json.loads(row["frontmatter"]), "provider")
                                          or "").strip().lower()))
    reserved = {row[0] for row in conn.execute("SELECT task_id FROM execution_reservations")}
    for hold in _cleanup_holds_read(conn):
        # An execution the supervisor is running is listed from its dispatch (`while_reserved`): its
        # reservation (running or ending) counts while it stands. A hold without a reservation
        # counts independently until every process group is proved gone.
        if hold.get("task_id") in reserved:
            continue
        held.append(_Access(
            exclusive=hold.get("access_class") != "declared",
            scopes=[(str(s["path"]), str(s["mode"])) for s in hold.get("scopes") or []
                    if isinstance(s, dict) and "path" in s and "mode" in s],
            resources=[str(r) for r in hold.get("resources") or []],
            provider=str(hold.get("provider") or ""), task_id=hold.get("task_id")))
    return held


def _admission(access: _Access, held: list[_Access], policy: dict) -> Optional[str]:
    """None when the task may start next to what is running, else the reason it waits."""
    if access.exclusive:
        return "exclusive_needs_idle" if held else None
    if any(item.exclusive for item in held):
        return "blocked_by_exclusive"
    if len(held) >= policy["global_capacity"]:
        return "global_capacity"
    limit = policy["provider_capacity"].get(access.provider) if access.provider else None
    if limit is not None and sum(1 for item in held if item.provider == access.provider) >= limit:
        return "provider_capacity"
    for item in held:
        shared = access.resources & item.resources
        if shared:
            return f"resource:{sorted(shared)[0]}"
        for path, mode in access.scopes:
            for other_path, other_mode in item.scopes:
                if (mode == "write" or other_mode == "write") and _overlaps(path, other_path):
                    return "scope_conflict"
    return None


def _lease_expiry(seconds: int = LEASE_SECONDS) -> str:
    return datetime.fromtimestamp(time.time() + seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reserve(conn, task_id: str, pairs: list[list[str]], worker: Optional[str],
             *, handoff: bool = False) -> str:
    """Take the place for a task that is becoming active. Raises when it does not fit:
    every way into `active` is checked here, whoever asked."""
    if conn.execute("SELECT 1 FROM execution_reservations WHERE task_id = ?", (task_id,)).fetchone():
        raise TransitionRefused(f"{task_id} cannot start: execution_ending")
    if maintenance_state(_db_root(conn)) is not None:
        raise TransitionRefused(f"{task_id} cannot start: maintenance is in progress")
    policy = _policy_row(conn)
    access = _access_of(pairs, task_id, policy["enabled_reader_profiles"])
    if access.invalid:
        raise TransitionRefused(f"{task_id} cannot start: access_policy_invalid ({access.invalid})")
    reason = _admission(access, _occupancy(conn, ignore_task=task_id), policy)
    if reason:
        raise TransitionRefused(f"{task_id} cannot start now: {reason}")
    return _reserve_with(conn, task_id, pairs, worker, uuid.uuid4().hex, handoff=handoff,
                         access=access, policy=policy)


def _reserve_with(conn, task_id: str, pairs: list[list[str]], worker: Optional[str], token: str, *,
                  handoff: bool, access: Optional[_Access] = None,
                  policy: Optional[dict] = None) -> str:
    policy = policy or _policy_row(conn)
    access = access or _access_of(pairs, task_id, policy["enabled_reader_profiles"])
    now = _now()
    conn.execute(
        "INSERT INTO execution_reservations (token, task_id, worker, provider, access_class, "
        "policy_revision, handoff, claimed_at, heartbeat_at, lease_expires_at, execution_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (token, task_id, worker, access.provider, "exclusive" if access.exclusive else "declared",
         policy["revision"], 1 if handoff else 0, now, now, _lease_expiry(), uuid.uuid4().hex))
    for path, mode in access.scopes:
        conn.execute("INSERT OR IGNORE INTO reservation_scopes (token, path, mode) VALUES (?, ?, ?)",
                     (token, path, mode))
    for name in sorted(access.resources):
        conn.execute("INSERT OR IGNORE INTO reservation_resources (token, name) VALUES (?, ?)",
                     (token, name))
    conn.execute("DELETE FROM claim_waits WHERE task_id = ?", (task_id,))
    return token


def _db_root(conn) -> Path:
    """The runtime directory of the open base (the folder of `state.sqlite`)."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2]).parent
    return solar_runtime.runtime_root()


def _check_token(conn, task_id: str, token: Optional[str]) -> None:
    """The current reservation's token is the only proof of ownership. A task with no
    reservation (active before they existed) needs none."""
    row = conn.execute("SELECT token FROM execution_reservations WHERE task_id = ?",
                       (task_id,)).fetchone()
    if row is None:
        return
    if not token:
        raise StaleToken(f"{task_id} is reserved: its execution token is required")
    if token != row["token"]:
        raise StaleToken(f"{task_id}: that execution token is not the current one")
    if conn.execute("SELECT 1 FROM execution_lifecycle WHERE token = ? AND ending_at IS NOT NULL",
                    (token,)).fetchone():
        raise StaleToken(f"{task_id}: that execution is ending")


class IdentityUnknown(Exception):
    """The process table could not be asked (denied, timed out, failed): its answer is unknown."""


def _process_identity(pid: int) -> Optional[str]:
    """Start time of a process as `ps` prints it; None only when `ps` answers that it is not
    running. Any failure to ask raises `IdentityUnknown`: nobody may be replaced on a guess."""
    import subprocess
    try:
        done = subprocess.run(["ps", "-o", "lstart=,stat=", "-p", str(int(pid))], capture_output=True,
                              text=True, check=False, timeout=10)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise IdentityUnknown(f"cannot ask the process table about {pid}: {exc}") from None
    out = done.stdout.strip()
    if out:
        parts = out.rsplit(None, 1)
        if len(parts) != 2:
            raise IdentityUnknown(f"the process table returned an unreadable identity for {pid}")
        started, state = parts
        return None if state.startswith("Z") else started
    if done.returncode == 1 and not done.stderr.strip():
        return None
    raise IdentityUnknown(f"the process table answered {done.returncode} for {pid}: "
                          f"{done.stderr.strip()[:120]}")


def _process_group(pid: int) -> int:
    try:
        return os.getpgid(int(pid))
    except ProcessLookupError:
        return int(pid)  # Gone already; retain a conservative group to verify.
    except OSError as exc:
        raise IdentityUnknown(f"cannot identify process group of {pid}: {exc}") from None


def _group_members(pgid: int) -> Optional[list[int]]:
    import subprocess
    try:
        done = subprocess.run(["ps", "-axo", "pid=,pgid=,stat="], capture_output=True,
                              text=True, check=False, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    members = []
    for line in done.stdout.splitlines():
        parts = line.split()
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        if int(parts[1]) == pgid and not parts[2].startswith("Z"):
            members.append(int(parts[0]))
    return members


# Existing native workspace writers measured on macOS, not reader profiles.
# Evidence: docs/tasks/2026-11-05-native-client-sandbox-133.md and
# docs/tasks/2026-11-05-antigravity-native-sandbox-136.md.
NATIVE_WRITING_PROVIDERS = frozenset({"claude", "codex", "agent", "agy"})


def _writing_provider(value) -> Optional[str]:
    if value is not None and not isinstance(value, str):
        raise StateError("subtask_authorization_required")
    return (value or "").strip().lower() or None


def writing_child_provider(parent_provider, declared_provider, allowed: list[str]) -> Optional[str]:
    """Keep a pinned parent pinned; otherwise an omitted provider stays automatic."""
    parent = _writing_provider(parent_provider)
    declared = _writing_provider(declared_provider)
    if declared and declared != parent:
        raise StateError("subtask_authorization_required")
    if parent and parent not in allowed:
        raise StateError("subtask_authorization_required")
    return parent


def writing_subtask_policy(fields: dict) -> dict:
    """The native writing route: inherited provider selection, whole workspace, macOS.

    This is inheritance of the existing client's permissions, not a new sandbox.
    Narrower scopes and external state-home grants have no verified writer adapter.
    """
    import sys
    policy = parse_subtask_policy(fields.get("subtask_policy"))
    parent_access = parse_access_policy(fields.get("access_policy"))
    workspace = os.environ.get("SOLAR_WORKSPACE", "")
    if (not policy or policy["version"] != 2 or not parent_access
            or parent_access["mode"] != "write" or not workspace
            or not Path(workspace).is_absolute() or not Path(workspace).is_dir()
            or sys.platform != "darwin"
            or not set(policy["providers"]).issubset(NATIVE_WRITING_PROVIDERS)
            or (_writing_provider(fields.get("provider")) is not None
                and _writing_provider(fields.get("provider")) not in policy["providers"])
            or fields.get("execution_profile") or fields.get("state_home")
            or fields.get("executor") or fields.get("local_command")
            or any(fields.get(k) != policy[k] for k in ("object", "scope", "effect"))):
        raise StateError("subtask_authorization_required")
    # The native command starts in the workspace. A smaller declaration would lie
    # about the client's work zone; additional parent grants are not inherited.
    zone = str(Path(workspace).resolve())
    access = policy["max_access"]
    if (access["scopes"] != [zone]
            or not any(str(Path(p).resolve()) == zone for p in parent_access["scopes"])
            or not set(access["resources"]).issubset(parent_access["resources"])):
        raise StateError("subtask_authorization_required")
    return policy


def _writing_child_matches(parent_fields, child, key) -> bool:
    policy = writing_subtask_policy(parent_fields)
    pairs = json.loads(child["frontmatter"])
    templates = [t for t in policy["templates"] if t["key"] == key]
    return (len(templates) == 1
            and _writing_provider(_field(pairs, "provider")) == writing_child_provider(
                parent_fields.get("provider"), _field(pairs, "provider"), policy["providers"])
            and parse_access_policy(_field(pairs, "access_policy")) == policy["max_access"]
            and all(_field(pairs, k) == policy[k] for k in ("object", "scope", "effect"))
            and not any(_field(pairs, k) for k in ("execution_profile", "state_home", "subtask_policy",
                                                  "executor", "local_command", "review_input_manifest",
                                                  "review_input_digest"))
            and current_definition(child["body"], _field(pairs, "title"),
                                   _field(pairs, "approved_definition")) == templates[0]["instructions"])


def _provenance_problem(conn, task_id: str) -> Optional[str]:
    """Derived claims require provenance and the unchanged, still-approved parent."""
    row = conn.execute("SELECT * FROM task_authorizations WHERE task_id = ?",
                       (task_id,)).fetchone()
    if row is None:
        task = conn.execute("SELECT parent_task_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        linked = conn.execute("SELECT 1 FROM task_links WHERE child_id = ?", (task_id,)).fetchone()
        return "subtask_authorization_required" if linked or (task and task[0]) else None
    parent = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["parent_id"],)).fetchone()
    if parent is None or parent["status"] not in ("queued", "active", "completed"):
        return "parent_revoked"
    pairs = json.loads(parent["frontmatter"])
    if approval_state(pairs, parent["body"]) or _field(pairs, "approved_digest") != row["parent_digest"]:
        return "parent_revoked"
    if conn.execute("SELECT 1 FROM cancellation_requests WHERE task_id = ?",
                    (row["parent_id"],)).fetchone():
        return "parent_revoked"
    try:
        policy = parse_subtask_policy(_field(pairs, "subtask_policy"))
        if policy and policy["version"] == 2:
            child = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            child_pairs = json.loads(child["frontmatter"])
            parent_fields = {key: _field(pairs, key) for key in MATERIAL_KEYS}
            if (needs_run_authorization(pairs) or _manifest_digest(policy) != row["manifest_digest"]
                    or _field(child_pairs, "parent_task_id") != row["parent_id"]
                    or _field(child_pairs, "subtask_key") != row["child_key"]
                    or not _writing_child_matches(parent_fields, child, row["child_key"])):
                return "subtask_authorization_required"
            return None
        catalog = json.loads(_field(pairs, "review_input_manifest") or "null")
        if (not policy or not isinstance(catalog, dict)
                or _manifest_digest(catalog) != row["manifest_digest"]
                or row["manifest_digest"] != _field(pairs, "review_input_digest")):
            return "subtask_authorization_required"
        templates = [t for t in policy["templates"] if t["key"] == row["child_key"]]
        entries = [e for e in catalog["reviews"] if e["key"] == row["child_key"]]
        child = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        child_pairs = json.loads(child["frontmatter"])
        if (len(templates) != 1 or len(entries) != 1
                or _field(child_pairs, "review_input_digest") != entries[0]["review_input_digest"]
                or templates[0]["inputs"] != [entries[0]["review_input_digest"]]
                or json.loads(_field(child_pairs, "review_input_manifest")) != entries[0]["manifest"]
                or _field(child_pairs, "parent_task_id") != row["parent_id"]
                or _field(child_pairs, "subtask_key") != row["child_key"]
                or _field(child_pairs, "provider") != entries[0]["manifest"]["provider"]
                or _field(child_pairs, "provider") not in policy["providers"]
                or _field(child_pairs, "execution_profile") != entries[0]["manifest"]["execution_profile"]
                or parse_access_policy(_field(child_pairs, "access_policy")) != policy["max_access"]
                or any(_field(child_pairs, key) != policy[key] for key in ("object", "scope", "effect"))
                or current_definition(child["body"], _field(child_pairs, "title"),
                                      _field(child_pairs, "approved_definition")) != templates[0]["instructions"]):
            return "subtask_authorization_required"
    except (StateError, ValueError, TypeError, KeyError):
        return "subtask_authorization_required"
    return None


def _manifest_digest(document) -> str:
    """Hash an already canonical approved manifest; state does not compose prompts."""
    return hashlib.sha256(_canonical_json(document).encode("utf-8")).hexdigest()


def _execution_snapshot(conn, task_id, token, profile=None):
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    reservation = conn.execute("SELECT token FROM execution_reservations WHERE task_id = ?",
                               (task_id,)).fetchone()
    if not row or row["status"] != "active" or not reservation or not token or reservation[0] != token:
        raise StaleToken("execution identity is not current")
    pairs = json.loads(row["frontmatter"])
    blocked = _continuation_reason(conn, task_id, "active", pairs, row["body"], stage="run")
    if blocked:
        # Its own error, outside the review-input recovery: nothing is reprepared or withdrawn.
        raise ContinuationInvariantBroken(blocked, f"{task_id}: {blocked}")
    if (approval_state(pairs, row["body"]) or _provenance_problem(conn, task_id)
            or conn.execute("SELECT 1 FROM cancellation_requests WHERE task_id = ?", (task_id,)).fetchone()):
        raise ReviewInputsInvalid("review_input_mismatch")
    fields = {key: _field(pairs, key) for key in MATERIAL_KEYS}
    if profile is not None and fields["execution_profile"] != profile:
        raise ReviewInputsInvalid("review_input_mismatch")
    return dict(fields=fields, definition=_field(pairs, "approved_definition"),
                digest=_field(pairs, "approved_digest"), claimed_by=row["claimed_by"])


def _record_authorization(conn, child_id, parent_id, child_key, parent_digest, manifest_digest):
    for task in (child_id, parent_id):
        if conn.execute("SELECT 1 FROM tasks WHERE id = ?", (task,)).fetchone() is None:
            raise StateError(f"no task {task}")
    same = conn.execute("SELECT * FROM task_authorizations WHERE parent_id = ? AND child_key = ?",
                        (parent_id, child_key)).fetchone()
    if same is not None:
        if (same["task_id"], same["manifest_digest"], same["parent_digest"]) != (
                child_id, manifest_digest, parent_digest):
            raise StateError("subtask_authorization_required")
        return False
    conn.execute("INSERT INTO task_authorizations (task_id, kind, parent_id, parent_digest, "
                 "manifest_digest, child_key, recorded_at) VALUES (?, 'derived', ?, ?, ?, ?, ?)",
                 (child_id, parent_id, parent_digest, manifest_digest, child_key, _now()))
    return True


def _claim_order(row) -> tuple:
    return (-_PRIORITY_RANK.get(row["priority"] or "", 0), row["created"] or "", row["id"])


def _ask_inside_workspace(pairs: list[list[str]]) -> bool:
    """True when the folder a question starts in, and every path it declares, are the workspace or below it.
    One physical-containment test (path_zones), the same one the zone shown to the user uses: real paths,
    whole directories, case folded where the volume is. Anything unreadable is not inside."""
    import path_zones
    try:
        manifest = json.loads(_field(pairs, "review_input_manifest") or "null")
        folder = json.loads(manifest["user_prompt"])["cwd"]
        workspace = os.environ.get("SOLAR_WORKSPACE", "").strip()
        access = parse_access_policy(_field(pairs, "access_policy"))
    except (KeyError, TypeError, ValueError, FormatError):
        return False
    if not workspace or not os.path.isabs(workspace):
        return False
    return all(path_zones.physically_inside_workspace(path, workspace)
               for path in [folder, *(access or {}).get("scopes", [])])


def run_risk(pairs: list[list[str]]) -> str:
    """`low` only when the executor itself confines the run: a restricted execution profile that has a
    verified implementation for this provider, and read-only access. Everything else, a task with no
    profile included, is `high`. What the task text says never counts.

    `ask_readonly_v1` is `low` on a weaker basis: the client is asked for its own read-only mode and may
    still read beyond its folder, so it is `low` only while the folder it starts in and every declared
    path are the workspace or inside it. Anything else is the user's call and waits for `task.authorize_run`."""
    profile = (_field(pairs, "execution_profile") or "").strip()
    provider = (_field(pairs, "provider") or "").strip().lower()
    if not profile or provider not in VERIFIED_PROFILES.get(profile, frozenset()):
        return "high"
    if profile == "ask_readonly_v1" and not _ask_inside_workspace(pairs):
        return "high"
    try:
        access = parse_access_policy(_field(pairs, "access_policy"))
    except FormatError:
        return "high"
    return "low" if access and access["mode"] == "read" else "high"


def unconfined_reason(pairs: list[list[str]]) -> Optional[str]:
    """Why the executor does not confine this task (None when it does): the plain reason `run_risk` is `high`."""
    if run_risk(pairs) == "low":
        return None
    profile = (_field(pairs, "execution_profile") or "").strip()
    provider = (_field(pairs, "provider") or "").strip().lower()
    if not profile:
        return "it has no restricted execution profile"
    if provider not in VERIFIED_PROFILES.get(profile, frozenset()):
        return f"profile {profile} has no verified implementation for provider {provider or '(none)'}"
    if profile == "ask_readonly_v1" and not _ask_inside_workspace(pairs):
        return "the folder it starts in, or a declared path, is outside the workspace"
    return "its access policy is not read-only"


def needs_run_authorization(pairs: list[list[str]]) -> bool:
    """A client-consented approval of a high-risk task is not yet permission to run it."""
    if _field(pairs, "approved_consent") != "client" or run_risk(pairs) == "low":
        return False
    digest = _field(pairs, "approved_digest")
    return not digest or _field(pairs, "run_authorized_digest") != digest


APPROVAL_WAIT_ENV = "SOLAR_APPROVAL_WAIT_HOURS"
APPROVAL_WAIT_DEFAULT_HOURS = 72.0
RUN_AUTHORIZATION_LABEL = "Run authorization pending"
RUN_AUTHORIZATION_EXPIRED_LABEL = "Run authorization wait expired"
_NOTICE_EVENTS = ("awaiting_approval", "approval_wait_expired")


def approval_wait_limit() -> Optional[float]:
    """Seconds a task may wait for `task.authorize_run`; None when waiting never expires.
    `SOLAR_APPROVAL_WAIT_HOURS` sets it (0 or less turns the expiry off); anything unreadable keeps the default."""
    raw = (os.environ.get(APPROVAL_WAIT_ENV) or "").strip()
    try:
        hours = float(raw) if raw else APPROVAL_WAIT_DEFAULT_HOURS
    except ValueError:
        hours = APPROVAL_WAIT_DEFAULT_HOURS
    if hours != hours:                      # NaN
        hours = APPROVAL_WAIT_DEFAULT_HOURS
    if hours <= 0 or hours == float("inf"):
        return None
    return hours * 3600.0


def _wait_ref(pairs: list[list[str]]) -> tuple[str, str, str]:
    """One wait is one approval (its digest and the row version it was made at, so approving the same
    content again is a new wait) at one occurrence (a recurring task's last run)."""
    return (_field(pairs, "approved_digest") or "", _field(pairs, "recurring_last_run") or "",
            _field(pairs, "approved_row_version") or "")


def _wait_since(conn, task_id: str, pairs: list[list[str]]) -> Optional[str]:
    digest, occurrence, approval = _wait_ref(pairs)
    found = conn.execute(
        "SELECT row FROM audit WHERE event = 'awaiting_approval' AND json_extract(row, '$.task_id') = ? "
        "AND json_extract(row, '$.digest') = ? AND json_extract(row, '$.occurrence') = ? "
        "AND json_extract(row, '$.approval') = ? ORDER BY seq LIMIT 1",
        (task_id, digest, occurrence, approval)).fetchone()
    if not found:
        return None
    data = json.loads(found[0])
    return data.get("since") or data["ts"]


def _wait_start(pairs: list[list[str]]) -> Optional[str]:
    """When a wait that no claim has recorded yet began: at the approval. A recurring task's later occurrence
    has no start or deadline until the claim that finds it, but the run can be authorized earlier."""
    if _field(pairs, "recurring_last_run"):
        return None
    start = _field(pairs, "approved_at") or ""
    try:
        datetime.fromisoformat(start.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None                       # an unreadable stamp is no start, never the year 1970
    return start


def _wait_deadline(since: Optional[str]) -> Optional[float]:
    limit = approval_wait_limit()
    return _epoch(since) + limit if since and limit is not None else None


def _wait_now() -> datetime:
    return datetime.now()


def _wait_info(conn, task_id: str, pairs: list[list[str]], moment: float) -> dict:
    """Project the wait without claiming the task or recording an expiry."""
    since = _wait_since(conn, task_id, pairs) or _wait_start(pairs)
    deadline = _wait_deadline(since)
    expires = None
    if deadline is not None:
        expires = datetime.fromtimestamp(deadline, timezone.utc).isoformat().replace("+00:00", "Z")
    return dict(since=since, expires_at=expires, expired=deadline is not None and moment >= deadline)


def run_authorization_status(wait: dict) -> dict:
    """The same display fields for the task console and the task query."""
    expired = wait["expired"]
    return dict(awaiting_approval=not expired, approval_wait_expired=expired,
                status_label=RUN_AUTHORIZATION_EXPIRED_LABEL if expired else RUN_AUTHORIZATION_LABEL)


def _awaiting(conn, row, pairs: list[list[str]], moment: datetime, record: bool) -> str:
    """The claim found a task that needs `task.authorize_run`. The first time for this content and
    occurrence it is written to `audit` (once, whatever the polling); past the limit the wait ends."""
    if not record:
        return "awaiting_approval"
    task_id = row["id"]
    digest, occurrence, approval = _wait_ref(pairs)
    since = _wait_since(conn, task_id, pairs)
    if since is None:
        since = _wait_start(pairs) or _now()          # the same start the views show before this record
        _audit(conn, "awaiting_approval", task_id=task_id, digest=digest, occurrence=occurrence,
               approval=approval, since=since, risk=run_risk(pairs), row_version=row["row_version"])
    deadline = _wait_deadline(since)
    if deadline is None or moment.timestamp() < deadline:
        return "awaiting_approval"
    if str(_field(pairs, "recurring") or "").lower() == "true":
        # Only this occurrence lapses: the schedule and the approval stay, the next one starts its own wait.
        # An open subtask batch is still that occurrence. Moving the stamp would make the next
        # window look already run while the batch is unfinished.
        if not _batch_open(pairs):
            _set_pair(pairs, "recurring_last_run", " " + _now())
            _write_task(conn, task_id, "queued", pairs, row["body"], insert=False)
        outcome = "occurrence_skipped"
    else:
        Session._withdraw_approval(conn, task_id, pairs, "approval_wait_expired", "approval-wait")
        boundary = _record_boundary(pairs, row["body"])
        _move(conn, task_id, "draft", "approval-wait", drop=APPROVAL_KEYS,
              fields={BOUNDARY_KEY: boundary} if boundary else None)
        outcome = "returned_to_draft"
    _audit(conn, "approval_wait_expired", task_id=task_id, digest=digest, occurrence=occurrence,
           approval=approval, outcome=outcome, waited_since=since)
    return "approval_wait_expired"


def _task_input_enabled(pairs: list[list[str]]) -> bool:
    """Only ordinary one-off agent tasks with an existing delivery route may pause."""
    return (
        bool(_field(pairs, "approved_row_version"))
        and str(_field(pairs, "recurring")).lower() != "true"
        and (_field(pairs, "executor") or "").lower() != "local"
        and not any(_field(pairs, key) for key in (
            "execution_profile", "parent_task_id", "subtask_policy", "continuation_policy",
            "state_home", "subtask_ids",
        ))
        and bool({"completed", "delivery"}.intersection(_csv(_field(pairs, "notify_when"))))
        and not _access_of(pairs).resources
    )


def _task_input_pending(conn, task_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM task_input_questions WHERE task_id = ? AND answer IS NULL AND closed_at IS NULL",
        (task_id,)).fetchone() is not None


def _eligibility(conn, row, pairs: list[list[str]], moment: datetime, *, manual: bool,
                 record: bool = True) -> Optional[str]:
    """`_task_eligibility`, where a task whose stored values cannot be read is not eligible instead
    of ending the pass for every other task."""
    try:
        return _task_eligibility(conn, row, pairs, moment, manual=manual, record=record)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        _log_unreadable(row, exc)
        return "task_unreadable"


_unreadable_logged: set = set()       # (task, row_version) already logged by this process


def _log_unreadable(row, exc: Exception) -> None:
    seen = (row["id"], row["row_version"])
    if seen not in _unreadable_logged:
        _unreadable_logged.add(seen)
        _LOG.warning("task_unreadable task=%s error=%s: %s", row["id"], type(exc).__name__, exc)


def _queued_pairs(row) -> Optional[list[list[str]]]:
    """The frontmatter of a queued task, or None (logged) when a damaged row cannot be read."""
    try:
        pairs = json.loads(row["frontmatter"])
        if not (isinstance(pairs, list) and all(
                isinstance(p, list) and len(p) == 2 and all(isinstance(v, str) for v in p) for p in pairs)):
            raise ValueError("the frontmatter is not a list of text pairs")
        "".join(v for p in pairs for v in p).encode("utf-8")      # text that could not be written back
        return pairs
    except (ValueError, TypeError) as exc:
        _log_unreadable(row, exc)
        return None


def _task_eligibility(conn, row, pairs: list[list[str]], moment: datetime, *, manual: bool,
                      record: bool = True) -> Optional[str]:
    """Why a queued task cannot be claimed for reasons of its own, or None.

    The worker's selection rules (the schedule window and the occurrence a recurring task already ran) are not
    applied when a person starts a task by name (`manual`), nor when the claim resumes an occurrence
    whose subtask batch is still open and has not started synthesis. A batch whose synthesis already
    started is not claimed again: that would replay it or consume the next occurrence. Everything else
    is revalidated at every claim, inside its transaction."""
    task_id = row["id"]
    if conn.execute("SELECT 1 FROM execution_reservations r JOIN execution_lifecycle l "
                    "ON l.token = r.token WHERE r.task_id = ? AND l.ending_at IS NOT NULL",
                    (task_id,)).fetchone():
        return "execution_ending"
    if conn.execute("SELECT 1 FROM cancellation_requests WHERE task_id = ?", (task_id,)).fetchone():
        return "cancellation_requested"
    if _task_input_pending(conn, task_id):
        return "awaiting_task_input"
    if _blocked(conn, pairs):
        return "blocked_by_dependency"
    # Issue #209: a bound task is admitted once, and only after its decision. Checked for manual
    # and automatic claims alike, outside the scheduling branch below.
    blocked = _continuation_reason(conn, task_id, row["status"], pairs, row["body"], stage="queue")
    if blocked:
        return blocked
    if not manual:
        if _batch_open(pairs) and _synthesis_started(pairs):
            return "subtask_synthesis_uncertain"
        if not _open_batch_continuation(pairs):
            not_ready = _recurring_ready(pairs, moment.timestamp())
            if not_ready:
                return not_ready
            stamp = (_field(pairs, "scheduled_time") or "").strip()
            if stamp not in ("", "now") and _clock_minutes(stamp) is None:
                return "schedule_invalid"             # saved before times were checked
            if not scheduled_now(stamp, _field(pairs, "scheduled_weekdays"),
                                 moment, _field(pairs, "scheduled_timezone"),
                                 recurring=str(_field(pairs, "recurring") or "").lower() == "true"):
                return "outside_schedule"
    reason = _approval_gate(conn, task_id, row["row_version"], pairs, row["body"], record=record)
    if reason:
        return reason
    if needs_run_authorization(pairs):
        return _awaiting(conn, row, pairs, moment, record)
    problem = _provenance_problem(conn, task_id)
    if problem:
        return problem
    if _access_of(pairs, task_id).invalid:
        return "access_policy_invalid"
    return None


def _drain_target(conn, policy: dict, moment: datetime, exclude: Optional[str] = None) -> Optional[str]:
    """The exclusive task that has waited long enough and now holds the line: from here on
    nothing else starts until the running tasks drain and it does. The first one in claim
    order wins, so priority among exclusives is kept. A task that is not eligible for
    other reasons (dependencies, schedule, approval) never becomes the target."""
    waits = {r["task_id"]: r for r in conn.execute("SELECT * FROM claim_waits")}
    if not waits:
        return None
    now_epoch = moment.timestamp()
    marks = ",".join("?" for _ in waits)
    rows = list(conn.execute(
        f"SELECT id, status, priority, created, frontmatter, body, row_version FROM tasks "
        f"WHERE status = 'queued' AND id IN ({marks})", list(waits)))
    rows.sort(key=_claim_order)
    for row in rows:
        if row["id"] == exclude:
            continue
        if now_epoch - _epoch(waits[row["id"]]["first_blocked_at"]) < policy["exclusive_wait_seconds"]:
            continue
        pairs = _queued_pairs(row)
        if pairs is None:
            continue
        if _access_of(pairs, profiles=policy["enabled_reader_profiles"]).exclusive and _eligibility(conn, row, pairs, moment, manual=False, record=False) is None:
            return row["id"]
    return None


def _note_wait(conn, task_id: str, access: _Access, reason: str, policy: dict, *,
               target: Optional[str], held: Optional[list] = None) -> None:
    """An exclusive task that cannot start starts its clock; once it is the drain target the
    reason is recorded, once, so starvation can be seen."""
    if not access.exclusive:
        return
    conn.execute("INSERT OR IGNORE INTO claim_waits (task_id, first_blocked_at, reason) "
                 "VALUES (?, ?, ?)", (task_id, _now(), reason))
    conn.execute("UPDATE claim_waits SET reason = ? WHERE task_id = ?", (reason, task_id))
    if target == task_id:
        row = conn.execute("SELECT first_blocked_at, drain_started_at FROM claim_waits "
                           "WHERE task_id = ?", (task_id,)).fetchone()
        if row and not row["drain_started_at"]:
            conn.execute("UPDATE claim_waits SET drain_started_at = ? WHERE task_id = ?",
                         (_now(), task_id))
            _audit(conn, "exclusive_drain_started", task_id=task_id,
                   first_blocked_at=row["first_blocked_at"],
                   exclusive_wait_seconds=policy["exclusive_wait_seconds"],
                   holding=sorted(item.task_id for item in (held if held is not None
                                                            else _occupancy(conn)) if item.task_id))


# -- continuation: one prepared task and a versioned human-decision wait (issue #209) --------------
#
# A continuation binds ONE ordinary draft task to ONE exact proposal that a human must approve or
# reject before the existing approval/queue path may run. It never creates, approves, queues or runs
# a task: it only decides whether the existing task operations may proceed, and it admits the task
# once. The task field `continuation_policy` and the row in `continuations` must agree; either half
# alone is an invalid (blocked) task, never an ordinary one.

CONTINUATION_VERSION = 1
_CONTINUATION_KEYS = frozenset({"version", "continuation_id", "proposal_ref", "proposal_digest",
                                "claim_before", "escalation_ref"})
_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#@+=-]{0,199}$")
# The closed set of authored task fields a preparation accepts. Nothing here can make the task a
# schedule, a review, a question, a child, a parent or a task with a local executor.
CONTINUATION_TASK_KEYS = ("object", "scope", "effect", "priority", "provider", "planet", "agent",
                          "responsibility", "notify_when", "access_policy")
# Declaring any of these makes the task something other than an ordinary one-off.
_CONTINUATION_FORBIDDEN = ("executor", "local_command", "local_timeout", "execution_profile",
                           "review_input_digest", "review_input_manifest", "subtask_policy",
                           "state_home", "parent_task_id", "subtask_key")
_CONTINUATION_PRE_CLAIM = ("draft", "planned")
_continuation_fault: Optional[Callable[[str], None]] = None     # test seam: raise at a named point


def _fault(point: str) -> None:
    if _continuation_fault is not None:
        _continuation_fault(point)


def _continuation_now() -> datetime:
    """The clock the deadline is read from. Always fresh; tests replace it."""
    return datetime.now(timezone.utc)


def continuation_time(value: Any) -> str:
    """A UTC spelling of a timezone-aware ISO-8601 instant; anything else is invalid."""
    if not isinstance(value, str) or not value.strip():
        raise FormatError("continuation_policy.claim_before must be a timezone-aware ISO-8601 time")
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise FormatError("continuation_policy.claim_before is not an ISO-8601 time") from None
    if moment.tzinfo is None:
        raise FormatError("continuation_policy.claim_before needs a time zone")
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if moment.microsecond else "%Y-%m-%dT%H:%M:%SZ")


def _instant(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def parse_continuation_policy(raw: Any) -> dict:
    """The canonical continuation policy. Absent is the caller's business; present-but-empty or
    null is invalid, never "undeclared". The policy holds no digest of the task that carries it."""
    if raw is None or (isinstance(raw, str) and raw.strip() in ("", "null")):
        raise FormatError("continuation_policy is empty")
    data = _load_json_object(raw, "continuation_policy")
    _closed(data, _CONTINUATION_KEYS, "continuation_policy")
    if data.get("version") != CONTINUATION_VERSION or not _is_int(data.get("version")):
        raise FormatError(f"continuation_policy.version must be {CONTINUATION_VERSION}")
    out: dict[str, Any] = dict(version=CONTINUATION_VERSION)
    for name in ("continuation_id", "proposal_ref"):
        if not isinstance(data.get(name), str) or not _REF_RE.match(data[name]):
            raise FormatError(f"continuation_policy.{name} is required and must be an opaque reference")
        out[name] = data[name]
    if not isinstance(data.get("proposal_digest"), str) or not _HEX64_RE.match(data["proposal_digest"]):
        raise FormatError("continuation_policy.proposal_digest must be a sha256 digest")
    out["proposal_digest"] = data["proposal_digest"]
    if "claim_before" in data:
        out["claim_before"] = continuation_time(data["claim_before"])
    if "escalation_ref" in data:
        if not isinstance(data["escalation_ref"], str) or not _REF_RE.match(data["escalation_ref"]):
            raise FormatError("continuation_policy.escalation_ref must be an opaque reference")
        out["escalation_ref"] = data["escalation_ref"]
    return out


CONTINUATION_QUESTION_MAX = 1000
# What a person writes back is kept whole or refused, never cut: a restriction in the tail of a comment
# must not vanish from what the planet reads. Bounded so the read surface stays small.
CONTINUATION_COMMENT_MAX = 2000
_TELEGRAM_MESSAGE_REF = re.compile(r"[1-9][0-9]*")
CONTINUATION_COMMENTS_MAX = 50
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def continuation_question(raw: Optional[str]) -> Optional[str]:
    """The question a wait asks: one short plain text (newlines allowed), or None."""
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip() or len(raw) > CONTINUATION_QUESTION_MAX or _CONTROL.search(raw):
        raise ContinuationError("continuation_invalid",
                                f"question must be plain text of 1 to {CONTINUATION_QUESTION_MAX} characters")
    return raw.strip()


def continuation_prep_input(fields: dict, title: str, instructions: str, proposal_ref: str,
                            proposal_digest: str, claim_before: Optional[str],
                            escalation_ref: Optional[str], question: Optional[str] = None) -> dict:
    """The closed input of the preparation fingerprint P: the authored task fields in their stored
    spelling, the instruction definition and the immutable wait configuration. No generated id,
    timestamp, approval metadata or mutable execution field can be part of it."""
    # The planet is identity (part of the occurrence key), not content: an alias of the same physical
    # planet must retry to the same pair.
    authored = {key: value for key, value in fields.items() if key != "planet"}
    prep = dict(version=CONTINUATION_VERSION,
                task=dict(sorted(dict(authored, title=json.dumps(title, ensure_ascii=False)).items())),
                instructions=instructions.rstrip(),
                proposal=dict(ref=proposal_ref, digest=proposal_digest, claim_before=claim_before,
                              escalation_ref=escalation_ref))
    if question is not None:          # absent for every wait prepared without one: their P is unchanged
        prep["question"] = question
    return prep


def continuation_prep_fingerprint(prep_input: dict) -> str:
    return hashlib.sha256(_canonical_json(prep_input).encode("utf-8")).hexdigest()


def _continuation_payload_fingerprint(continuation_id: str, outcome: str, proposal_digest: str,
                                      task_fingerprint: str, expected_revision: int) -> str:
    return hashlib.sha256(_canonical_json(dict(
        continuation_id=continuation_id, outcome=outcome, proposal_digest=proposal_digest,
        task_fingerprint=task_fingerprint, expected_revision=expected_revision)).encode("utf-8")).hexdigest()


def _continuation_identity(root: Path, planet: str) -> dict:
    """Workspace and planet identity, derived here and never taken from the caller: the owner
    workspace id and canonical path the runtime is pinned to, and the planet's physical path."""
    if not isinstance(planet, str) or not _SLUG_RE.match(planet):
        raise ContinuationError("continuation_planet_unknown", "planet must be a plain planet name")
    owner = _read_owner_file(Path(root))
    if owner is None:
        raise StateUnavailable("this runtime has no workspace owner")
    workspace = str(solar_runtime.canonical(str(owner.get("path") or "")))
    folder = Path(workspace) / "planets" / planet
    if not folder.is_dir():
        raise ContinuationError("continuation_planet_unknown", f"planet {planet} does not exist in this workspace")
    return dict(workspace_id=str(owner["workspace_id"]), workspace_path=workspace,
                planet_path=str(solar_runtime.canonical(folder)))


def _continuation_kind_problem(conn, task_id: Optional[str], pairs: list[list[str]]) -> Optional[str]:
    """Why this is not an ordinary one-off task (a continuation is only supported on those)."""
    if str(_field(pairs, "recurring") or "").lower() == "true":
        return "recurring"
    for key in _CONTINUATION_FORBIDDEN:
        if _field(pairs, key):
            return key
    if task_id and conn.execute("SELECT 1 FROM task_links WHERE child_id = ? OR parent_id = ?",
                                (task_id, task_id)).fetchone():
        return "linked"
    return None


def _continuation_identity_problem(conn, row, pairs: list[list[str]]) -> Optional[str]:
    try:
        owner = _read_owner_file(_db_root(conn))
    except StateError:
        return "continuation_identity_mismatch"
    if (owner is None or str(owner["workspace_id"]) != row["workspace_id"]
            or not _same_path(str(owner.get("path") or ""), row["workspace_path"])):
        return "continuation_identity_mismatch"
    planet = _field(pairs, "planet")
    if not planet or not _SLUG_RE.match(planet):
        return "continuation_identity_mismatch"
    try:
        folder = str(solar_runtime.canonical(Path(row["workspace_path"]) / "planets" / planet))
    except OSError:
        return "continuation_identity_mismatch"
    return None if folder == row["planet_path"] else "continuation_identity_mismatch"


def _continuation_binding_problem(conn, row, raw, status: str, pairs, body) -> Optional[str]:
    """Structural problems only: both halves of the membership, the immutable binding and the
    effective task kind. Nothing about the decision or the clock."""
    if row is None:
        return "continuation_row_missing" if raw is not None else None
    if raw is None:
        return "continuation_policy_removed"
    try:
        policy = parse_continuation_policy(value_of(raw))
    except FormatError:
        return "continuation_policy_invalid"
    if (policy["continuation_id"] != row["id"] or policy["proposal_ref"] != row["proposal_ref"]
            or policy["proposal_digest"] != row["proposal_digest"]
            or policy.get("claim_before") != row["claim_before"]
            or policy.get("escalation_ref") != row["escalation_ref"]):
        return "continuation_binding_diverged"
    problem = _continuation_identity_problem(conn, row, pairs)
    if problem:
        return problem
    if _continuation_kind_problem(conn, row["task_id"], pairs):
        return "continuation_task_kind_changed"
    if task_digest(status, pairs, body) != row["task_fingerprint"]:
        return "continuation_fingerprint_diverged"
    return None


def _continuation_expired(row) -> bool:
    return bool(row["claim_before"]) and not _continuation_now() < _instant(row["claim_before"])


def _continuation_reason(conn, task_id: str, status: str, pairs, body, *, stage: str) -> Optional[str]:
    """Why a bound task may not take the next step, or None. A task with neither half is legacy.

    stage `queue`: approval into the queue and a claim; the decision must be approved and current, the
    occurrence not yet consumed, the deadline not passed. stage `run`: adopting or executing an
    already-admitted task; the decision and the durable first-claim marker must both be there."""
    row = conn.execute("SELECT * FROM continuations WHERE task_id = ?", (task_id,)).fetchone()
    raw = _get_pair(pairs, "continuation_policy")
    if row is None and raw is None:
        return None
    problem = _continuation_binding_problem(conn, row, raw, status, pairs, body)
    if problem:
        return problem
    if stage == "run":
        if row["state"] != "approved":
            return "continuation_not_approved"
        return None if row["first_claim_at"] else "continuation_first_claim_missing"
    if row["first_claim_at"]:
        return "continuation_recovery_required"
    if row["state"] == "waiting":
        return "continuation_waiting"
    if row["state"] == "rejected":
        return "continuation_rejected"
    if _continuation_expired(row):
        return "continuation_expired"
    return None


def _continuation_consume(conn, task_id: str) -> Optional[str]:
    """Inside the claim transaction, right before queued -> active: read the clock now, check the
    deadline and persist the first-claim marker. A reason means: do not claim. The marker commits
    with the move to active, or not at all."""
    row = conn.execute("SELECT * FROM continuations WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    moment = _continuation_now()
    task = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?", (task_id,)).fetchone()
    problem = (_continuation_binding_problem(conn, row, _get_pair(json.loads(task["frontmatter"]),
                                                                  "continuation_policy"),
                                             task["status"], json.loads(task["frontmatter"]), task["body"])
               if task else "continuation_row_missing")
    if problem:
        return problem
    if row["first_claim_at"]:
        return "continuation_recovery_required"
    if row["state"] != "approved":
        return "continuation_waiting" if row["state"] == "waiting" else "continuation_rejected"
    if row["claim_before"] and not moment < _instant(row["claim_before"]):
        return "continuation_expired"
    marked = conn.execute("UPDATE continuations SET first_claim_at = ? WHERE id = ? AND first_claim_at IS NULL",
                          (moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), row["id"]))
    if marked.rowcount != 1:
        return "continuation_recovery_required"      # someone else consumed it: never claim twice
    _audit(conn, "continuation_first_claim", task_id=task_id, continuation_id=row["id"])
    return None


def _insert_on(conn, task_id, status, pairs, body, actor, imported=None) -> None:
    """The insertion primitives of `Session._insert`, on a connection that already holds the
    transaction. Callers that open their own transaction must not call `Session.task_create`."""
    if imported is not None and status in ("queued", "active"):
        blocked = _continuation_reason(conn, task_id, status, pairs, body,
                                       stage="run" if status == "active" else "queue")
        if blocked:
            raise ContinuationError(blocked, "an imported continuation cannot manufacture admission")
    _write_task(conn, task_id, status, pairs, body, insert=True, imported=imported)
    conn.execute("INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                 "VALUES (?, ?, NULL, ?, ?)", (task_id, _now(), status, actor))


def _continuation_receipt(conn, row) -> Optional[dict]:
    found = conn.execute("SELECT * FROM continuation_receipts WHERE continuation_id = ?",
                         (row["id"],)).fetchone()
    return None if found is None else dict(json.loads(found["receipt"]), request_key=found["request_key"])


def _continuation_ids(conn, row, *, created: bool) -> dict:
    task = conn.execute("SELECT status, row_version FROM tasks WHERE id = ?", (row["task_id"],)).fetchone()
    return dict(created=created, continuation_id=row["id"], task_id=row["task_id"],
                task_status=task["status"] if task else None,
                task_row_version=task["row_version"] if task else None,
                task_fingerprint=row["task_fingerprint"], prep_fingerprint=row["prep_fingerprint"],
                proposal_ref=row["proposal_ref"], proposal_digest=row["proposal_digest"],
                claim_before=row["claim_before"], escalation_ref=row["escalation_ref"],
                state=row["state"], revision=row["revision"])


def _continuation_message_row(conn, row, kind: str, message: dict, *,
                              revision=None, digest=None, fingerprint=None) -> bool:
    """One inbound message of a wait. A native message id seen twice is stored once (True when new)."""
    text = str(message.get("text") or "").strip()
    if not text:
        raise ContinuationError("continuation_invalid", "a recorded message has text")
    if len(text) > CONTINUATION_COMMENT_MAX:
        raise ContinuationError("continuation_comment_too_long",
                                f"an answer is at most {CONTINUATION_COMMENT_MAX} characters; nothing was recorded")
    placed = conn.execute(
        "INSERT OR IGNORE INTO continuation_messages (continuation_id, direction, kind, channel, conversation, "
        "message_ref, proposal_digest, task_fingerprint, revision, text, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (row["id"], "in", kind, str(message["channel"]), str(message["conversation"]),
         str(message["message_ref"]) if message.get("message_ref") else None, digest, fingerprint, revision,
         text, _now()))
    return placed.rowcount == 1


class _ContinuationMixin:
    """The continuation API of `Session`. One connection; each write is one transaction."""

    def continuation_member(self, task_id: str) -> bool:
        """True when either half of the membership exists: a row, or the field on the task."""
        row = self.conn.execute("SELECT frontmatter FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if self.conn.execute("SELECT 1 FROM continuations WHERE task_id = ?", (task_id,)).fetchone():
            return True
        return bool(row) and _get_pair(json.loads(row["frontmatter"]), "continuation_policy") is not None

    def continuation_prepare(self, *, planet: str, work_ref: str, step_id: str, title: str,
                             instructions: str, fields: dict, proposal_ref: str, proposal_digest: str,
                             claim_before: Optional[str] = None, escalation_ref: Optional[str] = None,
                             question: Optional[str] = None, actor: Optional[str] = None) -> dict:
        """Prepare the draft task and its wait together, in ONE transaction, or return the pair a
        previous identical preparation made (changing nothing). Same occurrence key with another
        fingerprint is a conflict. Nothing here queues, approves or runs anything."""
        for ref in (work_ref, step_id):
            if not isinstance(ref, str) or not _REF_RE.match(ref):
                raise ContinuationError("continuation_invalid", "work_ref and step_id are opaque references")
        unknown = sorted(set(fields) - set(CONTINUATION_TASK_KEYS))
        if unknown:
            raise ContinuationError("continuation_task_kind_unsupported",
                                    f"a continuation accepts only ordinary one-off task fields, not {', '.join(unknown)}")
        if fields.get("planet") != json.dumps(planet, ensure_ascii=False):
            raise ContinuationError("continuation_invalid", "the planet field must name the planet")
        identity = _continuation_identity(self.root, planet)
        try:
            wait = parse_continuation_policy(dict(
                version=CONTINUATION_VERSION, continuation_id="pending", proposal_ref=proposal_ref,
                proposal_digest=proposal_digest,
                **({"claim_before": claim_before} if claim_before is not None else {}),
                **({"escalation_ref": escalation_ref} if escalation_ref is not None else {})))
        except FormatError as exc:
            raise ContinuationError("continuation_invalid", str(exc)) from None
        claim_before = wait.get("claim_before")
        question = continuation_question(question)
        prep = continuation_prep_fingerprint(continuation_prep_input(
            fields, title, instructions, proposal_ref, proposal_digest, claim_before, escalation_ref, question))
        with _transaction(self.conn) as conn:
            found = conn.execute(
                "SELECT * FROM continuations WHERE workspace_id = ? AND planet_path = ? "
                "AND work_ref = ? AND step_id = ?",
                (identity["workspace_id"], identity["planet_path"], work_ref, step_id)).fetchone()
            if found is not None:
                if found["workspace_path"] != identity["workspace_path"]:
                    raise ContinuationError("continuation_identity_mismatch",
                                            "this occurrence belongs to another workspace path")
                if found["prep_fingerprint"] != prep:
                    raise ContinuationError(
                        "continuation_conflict",
                        "this work_ref and step_id were prepared with different content; retire the old "
                        "task and prepare a new step_id", continuation_id=found["id"], task_id=found["task_id"])
                member = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                                      (found["task_id"],)).fetchone()
                if member is None:
                    raise ContinuationError("continuation_row_missing", "the prepared task no longer exists",
                                            continuation_id=found["id"])
                diverged = _continuation_binding_problem(
                    conn, found, _get_pair(json.loads(member["frontmatter"]), "continuation_policy"),
                    member["status"], json.loads(member["frontmatter"]), member["body"])
                # A task that was approved, claimed or finished legitimately differs in content from the
                # draft; a draft still waiting must be unchanged, and a broken binding is always reported.
                waiting_draft = member["status"] == "draft" and found["state"] == "waiting"
                if diverged and (diverged != "continuation_fingerprint_diverged" or waiting_draft):
                    raise ContinuationError(diverged, "the prepared task no longer matches its binding",
                                            continuation_id=found["id"], task_id=found["task_id"])
                return _continuation_ids(conn, found, created=False)
            task_id, continuation_id = str(uuid.uuid4()), str(uuid.uuid4())
            policy = dict(wait, continuation_id=continuation_id)
            moment = datetime.now().astimezone().isoformat(timespec="seconds")
            ordered = [("title", json.dumps(title, ensure_ascii=False)), ("created", json.dumps(moment)),
                       ("updated", json.dumps(moment)), *fields.items(),
                       ("continuation_policy", _canonical_json(policy))]
            for key, value in ordered:
                _check_field(key, value)
            pairs = [[k, f" {v}" if v != "" else ""] for k, v in ordered]
            _check_unique(pairs)
            pairs.insert(0, ["id", " " + json.dumps(task_id)])
            _set_pair(pairs, "status", " draft")
            try:
                validate_material(pairs)
            except FormatError as exc:
                raise ContinuationError("continuation_invalid", str(exc)) from None
            if _continuation_kind_problem(conn, None, pairs):
                raise ContinuationError("continuation_task_kind_unsupported")
            body = f"\n# {title}\n\n{instructions.rstrip()}\n"
            fingerprint = material_digest(pairs, body)
            _insert_on(conn, task_id, "draft", pairs, body, actor)
            _fault("after_task")
            conn.execute(
                "INSERT INTO continuations (id, task_id, workspace_id, workspace_path, planet_path, "
                "work_ref, step_id, prep_fingerprint, task_fingerprint, proposal_ref, proposal_digest, "
                "claim_before, escalation_ref, question, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (continuation_id, task_id, identity["workspace_id"], identity["workspace_path"],
                 identity["planet_path"], work_ref, step_id, prep, fingerprint, proposal_ref,
                 proposal_digest, claim_before, escalation_ref, question, _now()))
            _fault("after_binding")
            _audit(conn, "continuation_prepared", task_id=task_id, continuation_id=continuation_id,
                   work_ref=work_ref, step_id=step_id, actor=actor)
            _fault("after_audit")
            created = conn.execute("SELECT * FROM continuations WHERE id = ?", (continuation_id,)).fetchone()
            return _continuation_ids(conn, created, created=True)

    def _continuation_row(self, task_id: str):
        return self.conn.execute("SELECT * FROM continuations WHERE task_id = ?", (task_id,)).fetchone()

    def continuation_receipt(self, task_id: str, request_key: str) -> dict:
        """Exact, read-only receipt lookup. No receipt means unconfirmed: a consumed gate grant is
        never evidence of a decision."""
        row = self._continuation_row(task_id)
        if row is None:
            return dict(found=False, status="no_continuation", task_id=task_id, request_key=request_key)
        stored = self.conn.execute(
            "SELECT * FROM continuation_receipts WHERE continuation_id = ? AND request_key = ?",
            (row["id"], request_key)).fetchone()
        if stored is None:
            other = _continuation_receipt(self.conn, row)
            return dict(found=False, status="unconfirmed", task_id=task_id, request_key=request_key,
                        continuation_id=row["id"],
                        resolved_with_other_key=bool(other),
                        message="No decision is recorded under this request key. Consuming a confirmation "
                                "grant is not a decision; a new attempt needs a new explicit confirmation.")
        return dict(found=True, status="recorded", task_id=task_id, request_key=request_key,
                    receipt=json.loads(stored["receipt"]))

    def _resolution_problem(self, conn, row, task, arguments: dict) -> Optional[tuple]:
        """(code, message) when this resolution may not be recorded now, else None. Shared by the
        preflight (no transaction) and the final write (inside the transaction)."""
        task_id = row["task_id"]
        pairs = json.loads(task["frontmatter"])
        payload = _continuation_payload_fingerprint(
            row["id"], arguments["outcome"], arguments["proposal_digest"], arguments["task_fingerprint"],
            arguments["expected_revision"])
        receipt = conn.execute("SELECT * FROM continuation_receipts WHERE continuation_id = ?",
                               (row["id"],)).fetchone()
        if receipt is not None:
            if receipt["request_key"] == arguments["request_key"] and receipt["payload_fingerprint"] != payload:
                return "continuation_receipt_conflict", "this request key already recorded a different decision"
            return "continuation_already_resolved", "a decision is already recorded; read the receipt instead"
        if row["state"] != "waiting":
            return "continuation_already_resolved", "a decision is already recorded; no new resolution is allowed"
        problem = _continuation_binding_problem(conn, row, _get_pair(pairs, "continuation_policy"),
                                                task["status"], pairs, task["body"])
        if problem:
            return problem, f"the continuation binding is not valid ({problem})"
        if arguments["proposal_digest"] != row["proposal_digest"]:
            return "continuation_proposal_mismatch", "the proposal digest is not the prepared proposal"
        if arguments["task_fingerprint"] != row["task_fingerprint"]:
            return "continuation_fingerprint_mismatch", "the task fingerprint is not the prepared task"
        if arguments["expected_revision"] != row["revision"]:
            return "continuation_revision_stale", "the continuation changed since it was read"
        if row["first_claim_at"]:
            return "continuation_recovery_required", "the occurrence was already admitted"
        if task["status"] not in _CONTINUATION_PRE_CLAIM:
            return "continuation_task_state_ineligible", f"the task is {task['status']}, not a pre-claim draft"
        if _continuation_expired(row):
            return "continuation_expired", "the deadline to admit this task has passed"
        return None

    def continuation_resolution_preflight(self, arguments: dict) -> dict:
        """Read-only: refuse, with a stable code, a resolution that could not be recorded now, and
        describe the stored proposal for the confirmation text. Holds no transaction."""
        task = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (arguments["task_id"],)).fetchone()
        row = self._continuation_row(arguments["task_id"])
        if task is None or row is None:
            raise ContinuationError("continuation_not_found", "no continuation is bound to that task")
        problem = self._resolution_problem(self.conn, row, task, arguments)
        if problem:
            raise ContinuationError(problem[0], problem[1], continuation_id=row["id"],
                                    request_key=arguments["request_key"])
        return self.continuation_view(arguments["task_id"])

    def continuation_confirmation_snapshot(self, arguments: dict) -> dict:
        """One read snapshot binds displayed task data to validated proposal data. End it before
        native human interaction. This is a read transaction, never the write-owning _transaction.
        Concurrent WAL writers cannot restore a different definition between these reads."""
        self.conn.execute("BEGIN")
        try:
            task = self.task_get(arguments["task_id"])
            wait = self.continuation_resolution_preflight(arguments)
            return dict(task=task, continuation=wait)
        finally:
            self.conn.execute("ROLLBACK")

    def continuation_resolve(self, arguments: dict, *, actor: Optional[str] = None,
                             channel: Optional[str] = None, via: str = "native_form",
                             comment: Optional[str] = None, message: Optional[dict] = None) -> dict:
        """Record approve or reject for the exact prepared proposal, with its receipt, in one
        transaction. The caller already obtained native confirmation; nothing here prompts."""
        with _transaction(self.conn) as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (arguments["task_id"],)).fetchone()
            row = conn.execute("SELECT * FROM continuations WHERE task_id = ?",
                               (arguments["task_id"],)).fetchone()
            if task is None or row is None:
                raise ContinuationError("continuation_not_found", "no continuation is bound to that task")
            problem = self._resolution_problem(conn, row, task, arguments)
            if problem:
                raise ContinuationError(problem[0], problem[1], continuation_id=row["id"],
                                        request_key=arguments["request_key"])
            moment, outcome = _now(), arguments["outcome"]
            state = "approved" if outcome == "approve" else "rejected"
            payload = _continuation_payload_fingerprint(
                row["id"], outcome, arguments["proposal_digest"], arguments["task_fingerprint"],
                arguments["expected_revision"])
            receipt = dict(continuation_id=row["id"], task_id=row["task_id"], outcome=outcome, state=state,
                           proposal_ref=row["proposal_ref"], proposal_digest=row["proposal_digest"],
                           task_fingerprint=row["task_fingerprint"], payload_fingerprint=payload,
                           revision_before=row["revision"], revision_after=row["revision"] + 1,
                           recorded_at=moment, via=via)
            if comment:
                if len(comment) > CONTINUATION_COMMENT_MAX:
                    raise ContinuationError("continuation_comment_too_long",
                                            f"a comment is at most {CONTINUATION_COMMENT_MAX} characters; "
                                            "nothing was decided")
                receipt["comment"] = comment
            changed = conn.execute("UPDATE continuations SET state = ?, resolved_at = ?, revision = revision + 1 "
                                   "WHERE id = ? AND state = 'waiting'", (state, moment, row["id"]))
            if changed.rowcount != 1:
                raise ContinuationError("continuation_already_resolved")
            _fault("after_resolution")
            if message:
                _continuation_message_row(conn, row, "decision", message,
                                          revision=arguments["expected_revision"],
                                          digest=arguments["proposal_digest"],
                                          fingerprint=arguments["task_fingerprint"])
            conn.execute("INSERT INTO continuation_receipts (continuation_id, request_key, payload_fingerprint, "
                         "outcome, recorded_at, receipt) VALUES (?, ?, ?, ?, ?, ?)",
                         (row["id"], arguments["request_key"], payload, outcome, moment, json.dumps(receipt, sort_keys=True)))
            _audit(conn, "continuation_resolved", task_id=row["task_id"], continuation_id=row["id"],
                   outcome=outcome, actor=actor, channel=channel, via=via, request_key=arguments["request_key"])
        return dict(receipt, request_key=arguments["request_key"])

    def continuation_open_questions(self, channel: str, conversation: str) -> list[dict]:
        """Waits in this conversation that were asked and have no decision yet, newest question first.
        A wait whose task already left the pre-claim states, or whose deadline passed, is not open."""
        found = []
        rows = self.conn.execute(
            "SELECT m.* FROM continuation_messages m WHERE m.channel = ? AND m.conversation = ? "
            "AND m.direction = 'out' AND m.kind = 'question' AND m.message_ref IS NOT NULL "
            "ORDER BY m.id DESC", (channel, conversation)).fetchall()
        for message in rows:                 # every sent question of an open wait: a reply to any of them counts
            wait = self.conn.execute("SELECT * FROM continuations WHERE id = ?",
                                     (message["continuation_id"],)).fetchone()
            task = self.conn.execute("SELECT status, title FROM tasks WHERE id = ?",
                                     (wait["task_id"],)).fetchone() if wait else None
            if (wait is None or task is None or wait["state"] != "waiting" or wait["first_claim_at"]
                    or task["status"] not in _CONTINUATION_PRE_CLAIM or _continuation_expired(wait)):
                continue
            found.append(dict(task_id=wait["task_id"], continuation_id=wait["id"], title=task["title"],
                              message_ref=message["message_ref"], proposal_digest=message["proposal_digest"],
                              task_fingerprint=message["task_fingerprint"], revision=message["revision"],
                              proposal_ref=wait["proposal_ref"], question=wait["question"]))
        return found

    def continuation_question_by_ref(self, channel: str, conversation: str, message_ref: str) -> Optional[dict]:
        """The wait a sent question belongs to, open or not, so a late answer can be told it is closed."""
        message = self.conn.execute(
            "SELECT continuation_id FROM continuation_messages WHERE channel = ? AND conversation = ? "
            "AND message_ref = ? AND direction = 'out' AND kind = 'question'",
            (channel, conversation, message_ref)).fetchone()
        if message is None:
            return None
        wait = self.conn.execute("SELECT * FROM continuations WHERE id = ?", (message["continuation_id"],)).fetchone()
        task = self.conn.execute("SELECT title FROM tasks WHERE id = ?", (wait["task_id"],)).fetchone() if wait else None
        if wait is None or task is None:
            return None
        if wait["state"] != "waiting" or wait["first_claim_at"]:
            state = "decided"
        else:
            state = "expired" if _continuation_expired(wait) else "closed"
        return dict(task_id=wait["task_id"], title=task["title"], state=state)

    def continuation_message_seen(self, channel: str, conversation: str, message_ref: str) -> bool:
        """True when this inbound message was already recorded (a decision or a comment)."""
        return self.conn.execute(
            "SELECT 1 FROM continuation_messages WHERE channel = ? AND conversation = ? AND message_ref = ? "
            "AND direction = 'in'", (channel, conversation, message_ref)).fetchone() is not None

    def continuation_comment(self, task_id: str, *, channel: str, conversation: str,
                             message_ref: Optional[str], text: str) -> dict:
        """Keep free text an answer carried that did not decide anything. The wait stays open; a comment
        never approves, queues or runs. Only a wait with no decision takes comments."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT * FROM continuations WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise ContinuationError("continuation_not_found", "no continuation is bound to that task")
            if row["state"] != "waiting":
                raise ContinuationError("continuation_already_resolved",
                                        "a decision is already recorded; a comment can no longer be added")
            held = conn.execute("SELECT COUNT(*) FROM continuation_messages WHERE continuation_id = ? "
                                "AND direction = 'in' AND kind = 'comment'", (row["id"],)).fetchone()[0]
            if held >= CONTINUATION_COMMENTS_MAX:
                raise ContinuationError("continuation_comment_limit",
                                        f"a wait keeps at most {CONTINUATION_COMMENTS_MAX} comments; decide it")
            new = _continuation_message_row(
                conn, row, "comment",
                dict(channel=channel, conversation=conversation, message_ref=message_ref, text=text),
                revision=row["revision"], digest=row["proposal_digest"], fingerprint=row["task_fingerprint"])
            if new:
                _audit(conn, "continuation_commented", task_id=task_id, continuation_id=row["id"], channel=channel)
            return dict(recorded=new, task_id=task_id, continuation_id=row["id"])

    def continuation_pending(self) -> list[dict]:
        """Every continuation that can still be decided, oldest first."""
        out = []
        for wait in self.conn.execute("SELECT * FROM continuations WHERE state = 'waiting' "
                                      "AND first_claim_at IS NULL ORDER BY created_at, rowid").fetchall():
            task = self.conn.execute("SELECT status, title FROM tasks WHERE id = ?", (wait["task_id"],)).fetchone()
            if task is None or task["status"] not in _CONTINUATION_PRE_CLAIM or _continuation_expired(wait):
                continue
            out.append(dict(task_id=wait["task_id"], title=task["title"], work_ref=wait["work_ref"],
                            step_id=wait["step_id"], proposal_ref=wait["proposal_ref"],
                            question=wait["question"], created_at=wait["created_at"],
                            claim_before=wait["claim_before"], revision=wait["revision"],
                            proposal_digest=wait["proposal_digest"], task_fingerprint=wait["task_fingerprint"]))
        return out

    def continuation_comments(self, continuation_id: str) -> list[dict]:
        """Every comment of a wait, oldest first and whole (writes refuse what would not fit)."""
        rows = self.conn.execute(
            "SELECT channel, message_ref, text, recorded_at FROM continuation_messages WHERE continuation_id = ? "
            "AND direction = 'in' AND kind = 'comment' ORDER BY id", (continuation_id,)).fetchall()
        return [dict(channel=r["channel"], message_ref=r["message_ref"], text=r["text"],
                     recorded_at=r["recorded_at"]) for r in rows]

    def continuation_notice_snapshot(self, task_id: str) -> dict:
        """Read the task and wait together, sharing the reservation transaction when present."""
        if self.conn.in_transaction:
            return dict(task=self.task_get(task_id), view=self.continuation_view(task_id))
        self.conn.execute("BEGIN")
        try:
            return dict(task=self.task_get(task_id), view=self.continuation_view(task_id))
        finally:
            self.conn.execute("ROLLBACK")

    def continuation_reserve_question(self, task_id: str, conversation: str, render) -> dict:
        """Serialize check and insert. A crash at any point after commit means uncertain delivery."""
        with _transaction(self.conn) as conn:
            snapshot = self.continuation_notice_snapshot(task_id)
            view, task = snapshot["view"], snapshot["task"]
            if not view or not task or not view.get("question"):
                return dict(status="no_question")
            if view["condition"] != "waiting":
                return dict(status="not_waiting", reason=view["reason"])
            prior = conn.execute(
                "SELECT delivery, message_ref FROM continuation_messages WHERE continuation_id = ? "
                "AND revision = ? AND direction = 'out' AND kind = 'question' AND channel = 'telegram' "
                "AND delivery IS NOT 'failed' ORDER BY id DESC LIMIT 1",
                (view["continuation_id"], view["revision"])).fetchone()
            if prior:
                if prior["message_ref"]:
                    return dict(status="already_sent")
                return dict(status="sent_unlinked" if prior["delivery"] == "sent" else "uncertain",
                            reason="Do not resend. Check the chat and decide with the native form.")
            text = render(task, view)
            attempt = conn.execute(
                "INSERT INTO continuation_messages (continuation_id, direction, kind, channel, conversation, "
                "proposal_digest, task_fingerprint, revision, text, recorded_at, delivery) "
                "VALUES (?, 'out', 'question', 'telegram', ?, ?, ?, ?, ?, ?, 'uncertain')",
                (view["continuation_id"], conversation, view["proposal_digest"], view["task_fingerprint"],
                 view["revision"], text, _now()))
            return dict(status="reserved", attempt=attempt.lastrowid, text=text)

    def continuation_finish_question(self, attempt: int, *, sent: bool, message_ref=None) -> None:
        """Only definite non-delivery releases the question for a later attempt."""
        with _transaction(self.conn) as conn:
            changed = conn.execute(
                "UPDATE continuation_messages SET delivery = ?, message_ref = ?, recorded_at = ? "
                "WHERE id = ? AND delivery = 'uncertain'",
                ("sent" if sent else "failed", message_ref if sent else None, _now(), attempt))
            if not changed.rowcount:
                raise StateError("question reservation not found")

    def continuation_view(self, task_id: str) -> Optional[dict]:
        """What a reader sees: the condition, a stable reason, exact refs, the next owner and how
        long the wait has lasted. Passive: nothing here notifies, closes or approves anything."""
        task = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        row = self._continuation_row(task_id)
        raw = _get_pair(json.loads(task["frontmatter"]), "continuation_policy") if task else None
        if row is None and raw is None:
            return None
        if row is None:
            return dict(task_id=task_id, condition="invalid", reason="continuation_row_missing", ready=False,
                        next_owner="planet")
        pairs = json.loads(task["frontmatter"])
        problem = _continuation_binding_problem(self.conn, row, raw, task["status"], pairs, task["body"])
        status = task["status"]
        if problem:
            condition, reason = "invalid", problem
        elif row["first_claim_at"]:
            condition = "recovery_required" if status in ("queued", "error", "draft", "planned") else "consumed"
            reason = "continuation_recovery_required" if condition == "recovery_required" else "continuation_consumed"
        elif status in TERMINAL_STATUSES:
            condition, reason = "retired", "continuation_retired"
        elif row["state"] == "waiting" and status not in _CONTINUATION_PRE_CLAIM:
            condition, reason = "invalid", "continuation_not_approved"
        elif row["state"] == "rejected":
            condition, reason = "rejected", "continuation_rejected"
        elif _continuation_expired(row):
            condition, reason = "expired", "continuation_expired"
        elif row["state"] == "waiting":
            condition, reason = "waiting", "continuation_waiting"
        else:
            condition, reason = "approved", "continuation_approved"
        owner = {"waiting": "human", "approved": "supervisor" if status == "queued" else "operator"
                 }.get(condition, "planet")
        end = _instant(row["resolved_at"]) if row["resolved_at"] else _continuation_now()
        age = max(0, int((end - _instant(row["created_at"])).total_seconds()))
        receipt = _continuation_receipt(self.conn, row)
        return dict(task_id=task_id, continuation_id=row["id"], condition=condition, reason=reason,
                    ready=condition == "approved", next_owner=owner, wait_age_seconds=age,
                    state=row["state"], revision=row["revision"], proposal_ref=row["proposal_ref"],
                    proposal_digest=row["proposal_digest"], task_fingerprint=row["task_fingerprint"],
                    claim_before=row["claim_before"], escalation_ref=row["escalation_ref"],
                    work_ref=row["work_ref"], step_id=row["step_id"], first_claim_at=row["first_claim_at"],
                    decision={key: receipt.get(key) for key in ("outcome", "comment", "via")} if receipt else None,
                    decision_request_key=receipt["request_key"] if receipt else None,
                    question=row["question"], comments=self.continuation_comments(row["id"]),
                    attention="passive: an attention item is a planet reference; Solar does not notify, "
                              "sync or close it, and closing it never approves anything")



# ---------------------------------------------------------------------------
# Session: the API every component uses
# ---------------------------------------------------------------------------

class Session(_ContinuationMixin):
    """One open connection, under the shared lock, with the format checked."""

    def __init__(self, conn: sqlite3.Connection, root: Path):
        self.conn = conn
        self.root = root

    # -- tasks -------------------------------------------------------------

    def task_create(self, fields: Iterable[tuple[str, str]] = (), body: str = "",
                    status: str = "draft", task_id: Optional[str] = None,
                    actor: Optional[str] = None) -> str:
        """Create a task. `fields` are (key, value) in order; values are written
        as `key: value`. Missing `id` and `status` keys are added in front."""
        if status not in CREATE_STATUSES:
            raise TransitionRefused(f"a task is created as {'/'.join(CREATE_STATUSES)}, not {status}")
        fields = list(fields)
        for key, value in fields:
            _check_field(key, value)
        if any(key == "continuation_policy" for key, _ in fields):
            raise ContinuationError("continuation_policy_immutable",
                                    "continuation_policy is written by preparation, not by task creation")
        pairs = [[k, f" {v}" if v != "" else ""] for k, v in fields]
        _check_unique(pairs)
        declared = value_of(_get_pair(pairs, "id")) or None   # an empty id is no id
        if task_id and declared and declared != task_id:
            raise StateError(f"task_id {task_id!r} and frontmatter id {declared!r} differ")
        task_id = _check_id(task_id or declared or str(uuid.uuid4()))
        # A declared id is kept as it was written. Only an id this call supplies
        # is written, JSON-encoded, so value_of() reads back exactly task_id.
        if _get_pair(pairs, "id") is None:
            pairs.insert(0, ["id", " " + json.dumps(task_id, ensure_ascii=False)])
        elif not declared:
            _set_pair(pairs, "id", " " + json.dumps(task_id, ensure_ascii=False))
        _set_pair(pairs, "status", f" {status}")
        if status == "queued":
            # Creating a task already queued is the caller's own approval (the queue
            # scripts). Derived children use materialize_children instead. It is recorded like any other, so the
            # claim finds a digest that covers exactly this content.
            for key, value in _approval_fields(self.conn, task_id, pairs, body, 1).items():
                _set_pair(pairs, key, f" {value}")
        self._insert(task_id, status, pairs, body, actor)
        return task_id

    def task_import(self, document: str, status: Optional[str] = None,
                    actor: str = IMPORT_ACTOR, log_path: Optional[str] = None,
                    source_name: Optional[str] = None) -> str:
        """Store a task document exactly as written: the pairs `parse_task_document`
        returns, untouched. Any status is accepted (this is how existing tasks
        enter). `status`, when given, wins over the frontmatter one and is written
        back into it — the folder a task sits in is the truth today."""
        pairs, body = parse_task_document(document)
        _check_unique(pairs)
        task_id = value_of(_get_pair(pairs, "id"))
        if not task_id:
            raise FormatError("an imported task needs an id in its frontmatter")
        _check_id(task_id)
        declared = value_of(_get_pair(pairs, "status"))
        final = status or declared
        if final not in STATUSES:
            raise FormatError(f"status {final!r} is not one of {', '.join(STATUSES)}")
        if final != declared:
            _set_pair(pairs, "status", f" {final}")
        imported = {k: v for k, v in (("log_path", log_path), ("source_name", source_name)) if v}
        self._insert(task_id, final, pairs, body, actor, imported)
        return task_id

    def _insert(self, task_id, status, pairs, body, actor, imported=None) -> None:
        with _transaction(self.conn) as conn:
            _insert_on(conn, task_id, status, pairs, body, actor, imported)

    def task_get(self, task_id: str) -> Optional[dict]:
        row = self.conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task_dict(row) if row else None

    TASK_PREFIX_MIN = 8

    def task_resolve_id(self, typed: str) -> str:
        """The full id for an operator-typed id: exact, or a prefix of at least TASK_PREFIX_MIN characters
        that matches exactly one task. Never guesses: no match, several matches and a short prefix refuse."""
        ids = [row[0] for row in self.conn.execute("SELECT id FROM tasks")]
        if typed in ids:                       # the literal id first: an id may hold leading or trailing spaces
            return typed
        typed = (typed or "").strip()
        if typed in ids:
            return typed
        if len(typed) < self.TASK_PREFIX_MIN:
            raise TaskPrefixError("task_prefix_too_short",
                                  f"give the full task id or at least {self.TASK_PREFIX_MIN} characters of it")
        matches = sorted(i for i in ids if i.startswith(typed))
        if not matches:
            raise TaskPrefixError("task_not_found", f"no task starts with {typed}")
        if len(matches) > 1:
            raise TaskPrefixError("task_prefix_ambiguous",
                                  f"{typed} matches {len(matches)} tasks; type more of the id")
        return matches[0]

    def audit_event(self, event: str, **row) -> None:
        """One audit row for an act that has no state transition of its own (a proposal, a send)."""
        with _transaction(self.conn) as conn:
            _audit(conn, event, **row)

    def task_authorization_readiness(self, task_id: str, *, expected_row_version: Optional[int] = None) -> dict:
        return authorization_readiness(task_id, self.task_get(task_id), expected_row_version)

    def task_definition_context(self, task_id: str) -> dict:
        """Resolve definition provenance through state, not a guess from task status."""
        task = self.task_get(task_id)
        if task is None:
            raise TransitionRefused(f"no task {task_id}")
        fresh = (task["status"] in ("draft", "planned") and not _has_run(self.conn, task_id)
                 and not _was_imported(self.conn, task_id))
        return task_context(task, fresh_definition=fresh)

    def task_prompt_context(self, task_id: str, *, token: str) -> dict:
        """Read the prompt after subtask preparation under the current claim."""
        with _transaction(self.conn) as conn:
            _check_token(conn, task_id, token)
            task = self.task_get(task_id)
            if task is None or task["status"] != "active":
                raise StaleToken(f"{task_id} is not active")
            return self.task_definition_context(task_id)

    def task_input_wait(self, task_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT question, asked_at, question_ref FROM task_input_questions "
            "WHERE task_id = ? AND answer IS NULL AND closed_at IS NULL", (task_id,)).fetchone()
        if row is None:
            return None
        return dict(question=row["question"], asked_at=row["asked_at"],
                    state="waiting" if row["question_ref"] else "unlinked")

    def task_input_context(self, task_id: str, *, token: str) -> Optional[dict]:
        """Return the last answered checkpoint for this approved execution, if any."""
        with _transaction(self.conn) as conn:
            _check_token(conn, task_id, token)
            task = self.task_get(task_id)
            if task is None or task["status"] != "active":
                raise StaleToken(f"{task_id} is not active")
            pairs = task["frontmatter"]
            if not _task_input_enabled(pairs):
                return None
            previous = conn.execute(
                "SELECT provider, chat_id, question, checkpoint, answer FROM task_input_questions "
                "WHERE task_id = ? AND approval_version = ? AND answer IS NOT NULL ORDER BY id DESC LIMIT 1",
                (task_id, _field(pairs, "approved_row_version"))).fetchone()
            return dict(previous) if previous is not None else {}

    def task_input_timing(self, task_id: str) -> Optional[dict]:
        """Trace elapsed, active and human-wait time from durable UTC timestamps."""
        waits = self.conn.execute(
            "SELECT id, asked_at, answered_at, closed_at FROM task_input_questions "
            "WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
        if not waits:
            row = self.conn.execute("SELECT frontmatter FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            try:
                eligible = _task_input_enabled(json.loads(row["frontmatter"]))
            except (TypeError, ValueError, AttributeError):
                return None
            if not eligible:
                return None
        clock = _now()

        def elapsed(start, end):
            delta = datetime.fromisoformat(end.replace("Z", "+00:00")) - datetime.fromisoformat(start.replace("Z", "+00:00"))
            return max(0, int(delta.total_seconds() * 1000))

        def interval(start, end, **evidence):
            return dict(started_at=start, ended_at=end, duration_ms=elapsed(start, end or clock), **evidence)

        runs = []
        active = None
        ended = None
        for seq, ts, old, new in self.conn.execute(
                "SELECT seq, ts, from_status, to_status FROM task_events WHERE task_id = ? ORDER BY seq", (task_id,)):
            if new == "active" and old != "active":
                active = (seq, ts)
                ended = None
            elif old == "active" and new != "active" and active is not None:
                runs.append(interval(active[1], ts, start_event=active[0], end_event=seq))
                active = None
            if new in TERMINAL_STATUSES and ended is None:
                ended = ts
            elif new in ("draft", "planned", "queued", "active"):
                ended = None
        if active is not None:
            runs.append(interval(active[1], None, start_event=active[0], end_event=None))
        if not runs:
            return None
        questions = [interval(row["asked_at"], row["answered_at"] or row["closed_at"],
                              question_id=row["id"], answered_at=row["answered_at"], closed_at=row["closed_at"])
                     for row in waits]
        started = runs[0]["started_at"]
        total = elapsed(started, ended or clock)
        running = sum(run["duration_ms"] for run in runs)
        waiting = sum(wait["duration_ms"] for wait in questions)
        return dict(started_at=started, ended_at=ended, elapsed_ms=total, active_ms=running, waiting_ms=waiting,
                    other_ms=max(0, total - running - waiting), runs=runs, waits=questions, source="timestamps")

    def task_input_measurement_provider(self, task_id: str, token: str) -> Optional[str]:
        """Verify the current ordinary task in a read snapshot before provider execution."""
        self.conn.execute("BEGIN")
        try:
            return self._task_input_measurement_provider(self.conn, task_id, token)
        finally:
            self.conn.execute("ROLLBACK")

    def _task_input_measurement_provider(self, conn, task_id, token):
        snapshot = _execution_snapshot(conn, task_id, token)
        task = self.task_get(task_id)
        pairs = task["frontmatter"]
        if not _task_input_enabled(pairs) or needs_run_authorization(pairs):
            raise ReviewInputsInvalid("task_input_measurement_invalid")
        previous = conn.execute(
            "SELECT provider FROM task_input_questions WHERE task_id = ? AND approval_version = ? "
            "AND answer IS NOT NULL ORDER BY id DESC LIMIT 1",
            (task_id, _field(pairs, "approved_row_version"))).fetchone()
        provider = previous["provider"] if previous is not None else snapshot["fields"]["provider"]
        return (provider or "").strip().lower() or None

    def task_input_pause(self, task_id: str, *, token: str, provider: str, chat_id: str,
                         question: str, checkpoint: str) -> Optional[int]:
        """Park this claim and persist its checkpoint before telling Telegram about it."""
        with _transaction(self.conn) as conn:
            _check_token(conn, task_id, token)
            task = self.task_get(task_id)
            if task is None or task["status"] != "active":
                raise StaleToken(f"{task_id} is not active")
            pairs = task["frontmatter"]
            if (not _task_input_enabled(pairs) or self.continuation_member(task_id)
                    or approval_state(pairs, task["body"]) is not None or needs_run_authorization(pairs)):
                raise TransitionRefused("task is not eligible to ask for information")
            if self.cancellation_requested(task_id):
                return None
            _move(conn, task_id, "queued", "await-task-input",
                  extra={"claimed_by": None, "claimed_at": None})
            return conn.execute(
                "INSERT INTO task_input_questions "
                "(task_id, approval_version, provider, chat_id, question, checkpoint, asked_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (task_id, _field(pairs, "approved_row_version"), provider, chat_id,
                 question, checkpoint, _now())).lastrowid

    def task_input_link(self, question_id: int, message_ref: str) -> bool:
        if not _TELEGRAM_MESSAGE_REF.fullmatch(message_ref or ""):
            return False
        with _transaction(self.conn) as conn:
            result = conn.execute("UPDATE task_input_questions SET question_ref = ? "
                                  "WHERE id = ? AND question_ref IS NULL", (message_ref, question_id))
            return result.rowcount == 1

    def task_input_answer(self, chat_id: str, question_ref: str, reply_ref: str, text: str) -> Optional[dict]:
        """Consume exactly one authenticated, direct Telegram reply. Claiming is still the worker's job."""
        with _transaction(self.conn) as conn:
            seen = conn.execute("SELECT task_id FROM task_input_questions WHERE chat_id = ? AND reply_ref = ?",
                                (chat_id, reply_ref)).fetchone() if reply_ref else None
            if seen is not None:
                return dict(result="duplicate", task_id=seen["task_id"])
            question = conn.execute("SELECT * FROM task_input_questions WHERE chat_id = ? AND question_ref = ?",
                                    (chat_id, question_ref)).fetchone()
            if question is None:
                return None
            task_id = question["task_id"]
            task = self.task_get(task_id)
            pairs = task["frontmatter"]
            if (question["closed_at"] or question["answer"] is not None or task["status"] != "queued"
                    or _field(pairs, "approved_row_version") != question["approval_version"]
                    or not _task_input_enabled(pairs) or approval_state(pairs, task["body"]) is not None
                    or self.cancellation_requested(task_id)):
                return dict(result="closed", task_id=task_id)
            if (not _TELEGRAM_MESSAGE_REF.fullmatch(reply_ref or "")
                    or not text.strip() or len(text) > CONTINUATION_COMMENT_MAX):
                return dict(result="invalid", task_id=task_id)
            conn.execute("UPDATE task_input_questions SET answer = ?, reply_ref = ?, answered_at = ? WHERE id = ?",
                         (text, reply_ref, _now(), question["id"]))
            _audit(conn, "task_input_answered", task_id=task_id, question_id=question["id"])
            return dict(result="accepted", task_id=task_id)

    def task_list(self, status: Optional[str] = None) -> list[dict]:
        sql = "SELECT * FROM tasks"
        args: tuple = ()
        if status:
            sql += " WHERE status = ?"
            args = (status,)
        sql += " ORDER BY created, id"
        return [_task_dict(r) for r in self.conn.execute(sql, args)]

    def task_export(self, task_id: str) -> str:
        task = self.task_get(task_id)
        if task is None:
            raise StateError(f"no task {task_id}")
        return render_task_document(task["frontmatter"], task["body"])

    def task_set(self, task_id: str, key: str, value: str) -> None:
        """Set one frontmatter key (not `status` or `id`: those have their own rules)."""
        if key in ("status", "id"):
            raise StateError(f"{key} is not set directly; use a transition")
        _check_field(key, value)
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise StateError(f"no task {task_id}")
            pairs = json.loads(row["frontmatter"])
            if key == "continuation_policy":
                raise ContinuationError("continuation_policy_immutable",
                                        "continuation_policy is written by preparation, not set")
            _set_pair(pairs, key, f" {value}" if value != "" else "")
            if self.continuation_member(task_id) and _continuation_kind_problem(conn, task_id, pairs):
                raise ContinuationError("continuation_task_kind_unsupported")
            _write_task(conn, task_id, row["status"], pairs, row["body"], insert=False)

    def stamp_recurring_occurrence(self, task_id: str) -> bool:
        """Record `recurring_last_run` for a claim that starts an occurrence.

        False when the task is not recurring, or when it already has an open subtask batch:
        resuming that batch must not move the stamp onto the continuation, or the next
        occurrence looks as if it had already run. The caller stamps only after the claim's
        hooks have passed."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise StateError(f"no task {task_id}")
            pairs = json.loads(row["frontmatter"])
            if str(_field(pairs, "recurring") or "").lower() != "true" or _batch_open(pairs):
                return False
            _set_pair(pairs, "recurring_last_run", " " + _now())
            _write_task(conn, task_id, row["status"], pairs, row["body"], insert=False)
            return True

    def task_notice_record(self, task_id: str, run: str, *, error: Optional[str] = None,
                           at: Optional[str] = None) -> bool:
        """Record how the notice of one run ended, in one transaction, only while that run is current.
        A new claim stamps a new `notify_run`; a notice that outlived its run records nothing and says so."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise StateError(f"no task {task_id}")
            pairs = json.loads(row["frontmatter"])
            if (_field(pairs, "notify_run") or "") != run:
                return False
            if error is not None and _field(pairs, "notify_delivered") == "true" \
                    and _field(pairs, "notify_delivered_run") == run:
                return False       # a confirmed delivery of this run prevails over a late failure record
            if error is None:
                updates = (("notify_status", "delivered"), ("notify_error", "null"),
                           ("notify_delivered_run", run), ("notify_delivered", "true"))
            else:
                updates = (("notify_status", "failed"), ("notify_error", error))
                if at:
                    updates += (("notify_attempted_at", at),)
            for key, value in updates:
                _check_field(key, value)
                _set_pair(pairs, key, f" {value}")
            _write_task(conn, task_id, row["status"], pairs, row["body"], insert=False)
            return True

    def task_notify_run(self, task_id: str) -> str:
        """The run a notice belongs to: the id stamped when the task was last claimed."""
        task = self.task_get(task_id)
        return (_field(task["frontmatter"], "notify_run") or "") if task else ""

    def task_transition(self, task_id: str, to_status: str,
                        expected_from: Optional[str | Iterable[str]] = None,
                        actor: Optional[str] = None,
                        rewrite_body: Optional[Callable[[str], str]] = None,
                        expected_row_version: Optional[int] = None,
                        token: Optional[str] = None,
                        **columns: Any) -> str:
        """Move a task. Refuses a move the table does not allow, or a task that is
        no longer where the caller saw it. Returns the status it came from.

        Moving to `active` takes a reservation like a claim does (and is refused when it
        does not fit); moving out of `active` needs the reservation's `token`.

        `rewrite_body`, when given, runs on the stored body inside this same
        transaction, so a status change and a body edit commit together or not
        at all.
        """
        allowed_from = ({expected_from} if isinstance(expected_from, str)
                        else set(expected_from) if expected_from else None)
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, row_version FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            current = row["status"]
            if allowed_from is not None and current not in allowed_from:
                raise TransitionRefused(f"{task_id} is {current}, not {'/'.join(sorted(allowed_from))}")
            _check_version(task_id, row["row_version"], expected_row_version)
            if current == "active" and conn.execute(
                    "SELECT 1 FROM transitions WHERE from_status = ? AND to_status = ?",
                    (current, to_status)).fetchone():
                _check_token(conn, task_id, token)      # an illegal move is refused as one first
            return _move(conn, task_id, to_status, actor, rewrite_body=rewrite_body,
                         extra=columns or None)

    def task_approve(self, task_id: str, actor: Optional[str] = None,
                     expected_row_version: Optional[int] = None, *,
                     consent: Optional[str] = None) -> str:
        """draft or planned -> queued. Never rewrites object, scope or effect.

        New work is approved from draft. A task already in planned, including
        one that was there before this verb existed, uses the same move.

        The approval records what was approved (`approved_digest`, `approved_at`,
        `approved_row_version` and the `approved_definition` snapshot), with or
        without `expected_row_version`: the claim refuses a task that has no
        approval covering its content. With the version the approval is also
        checked against the exact stored task, and a task that revises another is
        refused while that other can still run.

        `consent="client"` records that the queue entry rests on the client's own tool permission
        (the MCP operation, no form): a high-risk task then waits for `task_authorize_run`.
        """
        with _transaction(self.conn) as conn:
            row = conn.execute(
                "SELECT status, frontmatter, body, row_version, object, scope, effect "
                "FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] not in ("draft", "planned"):
                raise TransitionRefused(f"{task_id} is {row['status']}, not draft/planned")
            _check_version(task_id, row["row_version"], expected_row_version)
            pairs = json.loads(row["frontmatter"])
            blocked = _continuation_reason(conn, task_id, row["status"], pairs, row["body"], stage="queue")
            if blocked:
                raise ContinuationError(blocked, f"{task_id} cannot be queued: {blocked}")
            source_id = _field(pairs, "revises_task_id") if expected_row_version is not None else None
            if source_id:
                source = conn.execute("SELECT status, frontmatter FROM tasks WHERE id = ?",
                                      (source_id,)).fetchone()
                if source is not None:
                    repeats = str(_field(json.loads(source["frontmatter"]), "recurring") or "").lower() == "true"
                    if source["status"] in ("queued", "active") or (
                            source["status"] == "completed" and repeats):
                        raise TransitionRefused(
                            f"{task_id} revises {source_id}, which can still run; archive or cancel it first")
            fields = _approval_fields(conn, task_id, pairs, row["body"], row["row_version"])
            if consent == "client":
                fields["approved_consent"] = json.dumps("client")
            came = _move(conn, task_id, "queued", actor or "approve", fields=fields,
                         drop=("approved_consent", "run_authorized_digest"))
            after = conn.execute("SELECT object, scope, effect FROM tasks WHERE id = ?",
                                 (task_id,)).fetchone()
            if tuple(after) != (row["object"], row["scope"], row["effect"]):
                raise StateError(f"{task_id}: object, scope or effect changed")
        return came

    def task_authorize_run(self, task_id: str, *, expected_row_version: int,
                           actor: Optional[str] = None, channel: Optional[str] = None,
                           tty: Optional[str] = None, user: Optional[str] = None) -> dict:
        """Authorize this exact content to run: the one step left to confirm for a high-risk task.

        Bound to the stored `approved_digest`: any material edit withdraws the approval and with it this
        authorization. A recurring task keeps it for as long as its digest does not change."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body, row_version FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            readiness = authorization_readiness(task_id, row, expected_row_version)
            if not readiness["ready"]:
                raise TaskAuthorizationRefused(readiness)
            if readiness["execution_authorization"] == "satisfied":
                # Checked here, inside the transaction: a second authorization that raced the first is refused.
                raise TaskAuthorizationRefused(dict(readiness, ready=False, code="task_authorization_not_required"))
            pairs = json.loads(row["frontmatter"])
            digest = _field(pairs, "approved_digest")
            _set_pair(pairs, "run_authorized_digest", " " + json.dumps(digest))
            _write_task(conn, task_id, "queued", pairs, row["body"], insert=False)
            where = {key: value for key, value in dict(channel=channel, tty=tty, user=user).items() if value}
            _audit(conn, "task_run_authorized", task_id=task_id, actor=actor, digest=digest,
                   risk=run_risk(pairs), **where)
            version = conn.execute("SELECT row_version FROM tasks WHERE id = ?", (task_id,)).fetchone()[0]
        return dict(task_id=task_id, authorized=True, digest=digest, risk=run_risk(pairs), row_version=version)

    def task_return_to_draft(self, task_id: str, *, expected_row_version: int,
                             actor: Optional[str] = None,
                             reason: str = "return_to_draft") -> dict:
        """queued/error -> draft, withdrawing the approval, in one transaction.

        The id, the body, the schedule and the run counters stay. Only the
        `approved_*` fields go; their values are kept in `audit`
        (`task_approval_withdrawn`) next to the status event. It does not queue
        or run anything: the task needs a new approval to be claimed again.
        """
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body, row_version FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] not in ("queued", "error"):
                raise TransitionRefused(f"{task_id} is {row['status']}, not queued/error")
            _check_version(task_id, row["row_version"], expected_row_version)
            pairs = json.loads(row["frontmatter"])
            withdrawn = self._withdraw_approval(conn, task_id, pairs, reason, actor)
            boundary = _record_boundary(pairs, row["body"])
            _move(conn, task_id, "draft", actor or "return_to_draft", drop=APPROVAL_KEYS,
                  fields={BOUNDARY_KEY: boundary} if boundary else None)
            version = conn.execute("SELECT row_version FROM tasks WHERE id = ?",
                                   (task_id,)).fetchone()[0]
        return dict(task_id=task_id, from_status=row["status"], status="draft",
                    row_version=version, withdrawn=withdrawn)

    _has_run = staticmethod(_has_run)

    @staticmethod
    def _withdraw_approval(conn, task_id: str, pairs: list[list[str]], reason: str,
                           actor: Optional[str]) -> dict:
        """Record the approval that is about to be dropped. The caller drops the fields."""
        withdrawn = {key: value_of(_get_pair(pairs, key)) for key in APPROVAL_KEYS
                     if _get_pair(pairs, key) is not None and key != "approved_definition"}
        _audit(conn, "task_approval_withdrawn", task_id=task_id, reason=reason, actor=actor,
               **withdrawn)
        return withdrawn

    def task_update(self, task_id: str, *, expected_row_version: int,
                    allowed_status: Iterable[str], fields: Optional[dict] = None,
                    body: Optional[str] = None, definition: Optional[str] = None,
                    to_status: Optional[str] = None, actor: Optional[str] = None) -> dict:
        """Edit a task in one transaction. Refuses a status outside `allowed_status`
        (an active task keeps the instructions it started with) and a task that
        changed since the caller read it. Never activates: `to_status` may only be
        a move the transition table allows, and the caller names it.

        A queued task keeps its place and its approval while the edit leaves the
        approved digest as it was (a rename). An edit that changes what was approved
        sends it to draft in the same transaction and withdraws the approval
        (`task_approval_withdrawn` in `audit`): the worker cannot claim it until it
        is approved again. Run counters, `recurring_last_run` and the runtime
        sections already in the body are not touched.

        `body` replaces the whole body. `definition` replaces the instructions only
        and keeps what the runtime appended after earlier runs. Returns the new
        `row_version`, the status and the digest.
        """
        if body is not None and definition is not None:
            raise StateError("pass the whole body or the definition, not both")
        allowed = set(allowed_status)
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body, row_version FROM tasks "
                               "WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            current = row["status"]
            if current not in allowed:
                raise TransitionRefused(f"{task_id} is {current}, not {'/'.join(sorted(allowed))}")
            _check_version(task_id, row["row_version"], expected_row_version)
            if (to_status in ("queued", "active") and to_status != current
                    and self.continuation_member(task_id)):
                raise ContinuationError("continuation_requires_claim" if to_status == "active"
                                        else "continuation_requires_approval",
                                        "use task_approve and the normal claim flow")
            before = json.loads(row["frontmatter"])
            pairs = json.loads(row["frontmatter"])
            for key, value in (fields or {}).items():
                if key in ("status", "id"):
                    raise StateError(f"{key} is not set directly; use a transition")
                if key in APPROVAL_KEYS:
                    raise StateError(f"{key} is written by an approval, not set")
                if key == "continuation_policy":
                    raise ContinuationError("continuation_policy_immutable",
                                            "continuation_policy is written by preparation, not edited")
                _check_field(key, str(value))
                _set_pair(pairs, key, f" {value}" if value != "" else "")
            if (self.continuation_member(task_id)
                    and _continuation_kind_problem(conn, task_id, pairs)):
                raise ContinuationError("continuation_task_kind_unsupported",
                                        "a continuation is only supported on an ordinary one-off task")
            new_body = row["body"] if body is None else body
            received = None
            if definition is not None:
                new_body = definition
                received = definition_text(definition, value_of(_get_pair(pairs, "title")))
                # A task that ran, or that was queued (an import brings its results in the
                # body), keeps what the runtime wrote after its instructions. A draft that
                # never ran has no such content: its sections are the author's.
                known = _boundary(before)
                if (self._has_run(conn, task_id) or current not in ("draft", "planned")
                        or known is not None or _was_imported(conn, task_id)):
                    tail = runtime_tail(row["body"], value_of(_get_pair(before, "title")), known)
                    if tail:
                        if any(_is_runtime_heading(line) for line in received.splitlines()):
                            raise StateError(
                                f"{task_id}: the instructions of a task with recorded results "
                                "cannot contain a section named " + ", ".join(RUNTIME_SECTIONS))
                        new_body = definition.rstrip("\n") + "\n\n" + tail + "\n"
                _set_pair(pairs, BOUNDARY_KEY, " " + json.dumps(received))
            withdrawn = None
            # The digest of what the caller sent, before the results are put back: a section
            # named like a runtime one in the new instructions is still an instruction.
            after = (material_digest(pairs, new_body, definition=received)
                     if received is not None else current_digest(pairs, new_body))
            # An approval that does not cover the stored content (absent, legacy, mismatch)
            # is not kept through an edit either: the task goes to draft and is approved again.
            if current == "queued" and (after != current_digest(before, row["body"])
                                        or approval_state(before, row["body"]) is not None):
                withdrawn = self._withdraw_approval(conn, task_id, before, "material_edit", actor)
                if _get_pair(pairs, BOUNDARY_KEY) is None:
                    _record_boundary(pairs, row["body"])
                for key in APPROVAL_KEYS:
                    _drop_pair(pairs, key)
                to_status = "draft"
            status = current
            if to_status and to_status != current:
                if not conn.execute("SELECT 1 FROM transitions WHERE from_status = ? AND to_status = ?",
                                    (current, to_status)).fetchone():
                    raise TransitionRefused(f"{current} -> {to_status} is not an allowed transition")
                status = to_status
                _set_pair(pairs, "status", f" {status}")
                conn.execute("INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                             "VALUES (?, ?, ?, ?, ?)", (task_id, _now(), current, status, actor))
            old_title, new_title = (value_of(_get_pair(p, "title")) for p in (before, pairs))
            if old_title != new_title:
                _audit(conn, "task_renamed", task_id=task_id, actor=actor, status=status,
                       from_title=old_title, to_title=new_title)
            _write_task(conn, task_id, status, pairs, new_body, insert=False)
            version = conn.execute("SELECT row_version FROM tasks WHERE id = ?",
                                   (task_id,)).fetchone()[0]
        return dict(task_id=task_id, status=status, row_version=version,
                    digest=task_digest(status, pairs, new_body),
                    returned_to_draft=withdrawn is not None,
                    approval_withdrawn=withdrawn is not None)

    def task_archive(self, task_id: str, *, expected_row_version: int, reason: str,
                     actor: Optional[str] = None) -> dict:
        """Retire a task without deleting it. The row, its events and its body stay.

        A queued task (a recurrence waiting for its next run included) is
        cancelled and archived in one transaction, so it can no longer be
        claimed. An active task is refused: it stops first. A task other tasks
        wait on, or whose subtasks still run, is refused rather than releasing
        them by surprise.
        """
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, row_version FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            status = row["status"]
            if status == "archived":
                raise TransitionRefused(f"{task_id} is already archived")
            if status == "active":
                raise TransitionRefused(
                    f"{task_id} is active; request cancellation and archive it once it stopped")
            _check_version(task_id, row["row_version"], expected_row_version)
            for other in conn.execute(
                    "SELECT id, status, frontmatter FROM tasks WHERE id != ?", (task_id,)):
                if other["status"] in TERMINAL_STATUSES:
                    continue
                if task_id in _csv(_field(json.loads(other["frontmatter"]), "blocked_by_task_ids")):
                    raise TransitionRefused(f"{other['id']} is waiting on {task_id}")
            for child in conn.execute("SELECT child_id FROM task_links WHERE parent_id = ?", (task_id,)):
                state = conn.execute("SELECT status FROM tasks WHERE id = ?", (child[0],)).fetchone()
                if state is not None and state[0] not in TERMINAL_STATUSES:
                    raise TransitionRefused(f"subtask {child[0]} of {task_id} is still {state[0]}")
            pairs = json.loads(row["frontmatter"])
            recurring = str(_field(pairs, "recurring") or "").lower() == "true"
            if status == "queued":
                _move(conn, task_id, "cancelled", actor or "archive")
            _move(conn, task_id, "archived", actor or "archive", fields={
                "archived_at": json.dumps(_now()),
                "archived_reason": json.dumps(reason),
                "archived_from": json.dumps(status),
            })
            events = conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ?",
                                  (task_id,)).fetchone()[0]
            version = conn.execute("SELECT row_version FROM tasks WHERE id = ?",
                                   (task_id,)).fetchone()[0]
        return dict(task_id=task_id, from_status=status, status="archived",
                    cancelled_first=status == "queued", recurring=recurring,
                    history_events=events, row_version=version)

    def task_requeue(self, task_id: str, actor: Optional[str] = None,
                     expected_row_version: Optional[int] = None) -> str:
        """error -> queued only while content approval is valid.

        Absent, legacy or mismatching approvals raise `TaskAuthorizationRefused`
        with `task_approval_required` and a direct draft-recovery operation. A
        valid unchanged approval keeps its execution consent. The generated
        error is cut only after the approved definition, and the resulting body
        is revalidated before the body edit and transition commit together.
        """
        with _transaction(self.conn) as conn:
            row = conn.execute(
                "SELECT status, frontmatter, body, row_version "
                "FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] != "error":
                raise TransitionRefused(f"{task_id} is {row['status']}, not error")
            _check_version(task_id, row["row_version"], expected_row_version)
            pairs = json.loads(row["frontmatter"])
            blocked = _continuation_reason(conn, task_id, row["status"], pairs, row["body"], stage="queue")
            if blocked:
                raise ContinuationError(blocked, f"{task_id} cannot be requeued: {blocked}")
            title = _field(pairs, "title")

            def refuse(approval: str) -> None:
                readiness = authorization_readiness(task_id, dict(
                    id=task_id, status=row["status"], frontmatter=pairs,
                    body=row["body"], row_version=row["row_version"]),
                    expected_row_version)
                recovery = "return it to draft and approve it again"
                if approval == "mismatch":
                    recovery = ("return it to draft, remove any unapproved failure text from the draft, "
                                "and approve it again")
                readiness.update(
                    code="task_approval_required",
                    content_approval=approval,
                    message=f"{task_id}: content approval is {approval}; {recovery}",
                    next_operation=dict(tool="solar_execute", arguments=dict(
                        operation="task.return_to_draft", arguments=dict(
                            task_id=task_id, expected_row_version=row["row_version"]))))
                raise TaskAuthorizationRefused(readiness)
            approval = approval_state(pairs, row["body"])
            if approval is not None:
                refuse(approval)
            snapshot = _field(pairs, "approved_definition")
            text = definition_text(row["body"], title)
            tail = _after_snapshot(text, snapshot)
            # A missing line break after the snapshot can leave a generated error
            # outside the trim boundary even when the fallback digest still matches.
            if (snapshot is not None and text.startswith(snapshot) and tail is None
                    and any(line.rstrip("\r\n") == "## Execution Error"
                            for line in text[len(snapshot):].splitlines(keepends=True))):
                refuse("mismatch")
            requeued_body = _strip_execution_error(
                row["body"], title=title, approved_definition=snapshot)
            approval_after_trim = approval_state(pairs, requeued_body)
            if approval_after_trim is not None:
                refuse(approval_after_trim)
            came = _move(conn, task_id, "queued", actor or "requeue",
                         rewrite_body=lambda _body: requeued_body)
        return came

    def task_cancel(self, task_id: str, actor: Optional[str] = None,
                    expected_row_version: Optional[int] = None) -> dict:
        """Cancel a queued task, or record the request for an active one.

        Only `queued` and `active`, the same limit as the plan. A queued task
        moves to cancelled. An active task stays active until the worker stops
        it. The request and the status change, when there is one, are one
        transaction: a refused transition leaves no request behind. Object,
        scope and effect are left as they were.
        """
        with _transaction(self.conn) as conn:
            row = conn.execute(
                "SELECT status, frontmatter, body, object, scope, effect, row_version "
                "FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            status = row["status"]
            if status not in ("queued", "active"):
                raise TransitionRefused(f"{task_id} is {status}, not queued/active")
            _check_version(task_id, row["row_version"], expected_row_version)
            before = (row["object"], row["scope"], row["effect"])
            conn.execute(
                "INSERT OR IGNORE INTO cancellation_requests (task_id, requested_at) VALUES (?, ?)",
                (task_id, _now()))
            task_status = status
            if status == "queued":
                if not conn.execute(
                        "SELECT 1 FROM transitions WHERE from_status = ? AND to_status = ?",
                        ("queued", "cancelled")).fetchone():
                    raise TransitionRefused("queued -> cancelled is not an allowed transition")
                pairs = json.loads(row["frontmatter"])
                _set_pair(pairs, "status", " cancelled")
                _write_task(conn, task_id, "cancelled", pairs, row["body"], insert=False)
                conn.execute(
                    "INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (task_id, _now(), "queued", "cancelled", actor or "cancel"))
                task_status = "cancelled"
            after = conn.execute(
                "SELECT object, scope, effect FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if after is None or tuple(after) != before:
                raise StateError(f"{task_id}: object, scope or effect changed")
        return dict(task_id=task_id, status="cancellation_requested", task_status=task_status)

    def tasks_unapproved(self) -> list[dict]:
        """Queued tasks the worker will not claim because no approval covers them:
        `[{id, title, reason}]`, reason `absent`, `legacy` or `mismatch`. What an upgrade
        leaves behind for rows queued by an earlier version."""
        found = []
        for row in self.conn.execute(
                "SELECT id, title, frontmatter, body FROM tasks WHERE status = 'queued' "
                "ORDER BY created, id"):
            try:
                reason = approval_state(json.loads(row["frontmatter"]), row["body"])
            except ValueError:
                reason = "absent"          # a record that cannot be read carries no approval
            if reason:
                found.append(dict(id=row["id"], title=row["title"], reason=reason))
        return found

    def task_claim(self, task_id: str, worker: str) -> bool:
        """queued -> active, atomically. True: it is yours. False: it exists and is no
        longer queued (someone else got it), or its approval does not cover what is
        stored, or it does not fit next to what runs (`task_claim_detail` says which). A
        task that does not exist raises."""
        return self.task_claim_detail(task_id, worker)["claimed"]

    def task_claim_detail(self, task_id: str, worker: str, *,
                          stamp_last_run: bool = False, now: Optional[datetime] = None) -> dict:
        """`task_claim` with the reason it was refused: `not_queued`, the
        `approval_digest_mismatch` reason (`absent`, `legacy`, `mismatch`), or what keeps it
        from starting (`maintenance`, `cancellation_requested`, `blocked_by_dependency`,
        `parent_revoked`, `access_policy_invalid`, `drain_barrier` and the capacity reasons
        of the reservation). A claim that is refused changes nothing in the task, so a
        recurring one keeps its cadence. Claimed, it returns the execution `token` that
        completing, releasing and cleaning up need.

        This is the manual activation: it applies the same approval, dependency,
        cancellation and reservation rules as the worker. The schedule window and the
        already-ran-occurrence check are the worker's selection rules and are not applied to a
        task a person starts by name. With `stamp_last_run` a recurring task gets its
        `recurring_last_run` in the same transaction as the claim."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT id, status, frontmatter, body, row_version, priority, "
                               "created FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise StateError(f"no task {task_id}")
            if row["status"] != "queued":
                return dict(claimed=False, reason="not_queued")
            if maintenance_state(self.root) is not None:
                return dict(claimed=False, reason="maintenance")
            pairs = _queued_pairs(row)
            if pairs is None:
                return dict(claimed=False, reason="task_unreadable")
            moment = now or datetime.now()
            reason = _eligibility(conn, row, pairs, moment, manual=True)
            if reason:
                return dict(claimed=False, reason=reason)
            policy = _policy_row(conn)
            target = _drain_target(conn, policy, moment, exclude=task_id)
            access = _access_of(pairs, task_id, policy["enabled_reader_profiles"])
            if target:
                _note_wait(conn, task_id, access, "drain_barrier", policy, target=None)
                return dict(claimed=False, reason="drain_barrier")
            reason = _admission(access, _occupancy(conn), policy)
            if reason:
                _note_wait(conn, task_id, access, reason, policy, target=None)
                return dict(claimed=False, reason=reason)
            admitted = _continuation_consume(conn, task_id)
            if admitted:
                return dict(claimed=False, reason=admitted)
            stamp = {}
            # A continuation already stamped this occurrence when phase 1 was claimed.
            if (stamp_last_run and str(_field(pairs, "recurring") or "").lower() == "true"
                    and not _batch_open(pairs)):
                stamp = {"recurring_last_run": _now()}
            _move(conn, task_id, "active", worker, fields=stamp,
                  extra={"claimed_by": worker, "claimed_at": _now()}, handoff=True,
                  continuation_admitted=True)
            token = conn.execute("SELECT token FROM execution_reservations WHERE task_id = ?",
                                 (task_id,)).fetchone()[0]
        return dict(claimed=True, reason=None, token=token)

    def task_status(self, task_id: str) -> Optional[str]:
        """The status column. It replaced the directory the task file used to sit in."""
        row = self.conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return row[0] if row else None

    def task_field(self, task_id: str, key: str) -> Optional[str]:
        task = self.task_get(task_id)
        if task is None:
            raise StateError(f"no task {task_id}")
        return _field(task["frontmatter"], key)

    def task_snapshot(self, task_id: str) -> dict:
        """Status, frontmatter and body for the same attempt, plus its information reply chat if any."""
        task = self.task_get(task_id)
        if task is None:
            raise StateError(f"no task {task_id}")
        snapshot = dict(id=task_id, status=task["status"], body=task["body"] or "",
                        fields={k: value_of(rest) for k, rest in task["frontmatter"]})
        chat = self.conn.execute(
            "SELECT chat_id FROM task_input_questions WHERE task_id = ? AND approval_version = ? "
            "AND answer IS NOT NULL ORDER BY id DESC LIMIT 1",
            (task_id, snapshot["fields"].get("approved_row_version"))).fetchone()
        if chat is not None:
            snapshot["input_chat_id"] = chat["chat_id"]
        return snapshot

    def task_find_origin(self, origin_request_id: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT id FROM tasks WHERE origin_request_id = ? ORDER BY created, id LIMIT 1",
            (origin_request_id,)).fetchone()
        return row[0] if row else None

    def task_find_subtask_key(self, key: str) -> Optional[str]:
        """The child whose frontmatter `subtask_key` is `key`, if one exists."""
        for task in self.task_list():
            if _field(task["frontmatter"], "subtask_key") == key:
                return task["id"]
        return None

    def task_unset(self, task_id: str, key: str) -> None:
        if key in ("status", "id"):
            raise StateError(f"{key} is not removed directly")
        if key == "continuation_policy":
            raise ContinuationError("continuation_policy_immutable",
                                    "continuation_policy is written by preparation, not removed")
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise StateError(f"no task {task_id}")
            pairs = json.loads(row["frontmatter"])
            _drop_pair(pairs, key)
            _write_task(conn, task_id, row["status"], pairs, row["body"], insert=False)

    def task_set_body(self, task_id: str, body: str) -> None:
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise StateError(f"no task {task_id}")
            _write_task(conn, task_id, row["status"], json.loads(row["frontmatter"]),
                        body, insert=False)

    def task_record(self, task_id: str, *, pid: Optional[int] = None,
                    log_path: Optional[str] = None, token: Optional[str] = None) -> None:
        """Remember the worker pid or the log path. Neither is a status change. Recording
        a pid claims to own the execution, so it needs the reservation's `token`."""
        extra = {}
        if pid is not None:
            extra["pid"] = pid
        if log_path is not None:
            extra["log_path"] = log_path
        if not extra:
            return
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise StateError(f"no task {task_id}")
            if pid is not None:
                _check_token(conn, task_id, token)
                if token:
                    conn.execute("INSERT OR IGNORE INTO execution_groups VALUES (?, ?)",
                                 (token, _process_group(pid)))
            _write_task(conn, task_id, row["status"], json.loads(row["frontmatter"]),
                        row["body"], insert=False, extra=extra)

    def task_claim_next(self, worker: str, *, exclude: Iterable[str] = (),
                        now: Optional[datetime] = None) -> Optional[dict]:
        """Claim the next queued task that is ready, in one transaction.

        Order is priority (high, then normal, then low), then `created`, then id.
        A queued task with a cancellation request is cancelled and skipped. A
        task waiting on another, a recurring task whose occurrence already ran (or that has no schedule), one
        outside its schedule window, or one whose approval does not cover what is
        stored (`approval_digest_mismatch`) is left queued. So is a task that does
        not fit next to what runs: the global capacity, a provider limit, a scope
        that a writer shares, a resource held, or an unknown (legacy) task, which
        runs alone. `exclude` skips ids the caller already tried (a hook blocked
        them and they were released). Returns the claimed task with its execution
        `token`, or None when nothing could start; `task_claim_next_detail` says why.
        Hooks are not run here.
        """
        result = self.task_claim_next_detail(worker, exclude=exclude, now=now)
        task = result["task"]
        if task is not None:
            task["token"] = result["token"]
        return task

    def task_claim_next_detail(self, worker: str, *, exclude: Iterable[str] = (),
                               now: Optional[datetime] = None) -> dict:
        """`task_claim_next` with what it learned: `{task, token, waiting}` where
        `waiting` lists `{id, reason}` for the eligible tasks that did not start."""
        moment = now or datetime.now()
        now_epoch = moment.timestamp()
        skipped = set(exclude)
        claimed: Optional[str] = None
        waiting: list[dict] = []
        with _transaction(self.conn) as conn:
            if maintenance_state(self.root) is not None:
                return dict(task=None, token=None, waiting=[dict(id=None, reason="maintenance")])
            policy = _policy_row(conn)
            rows = list(conn.execute(
                "SELECT id, status, priority, created, frontmatter, body, row_version FROM tasks "
                "WHERE status = 'queued'"))
            rows.sort(key=_claim_order)
            target = _drain_target(conn, policy, moment)
            held = _occupancy(conn)
            ineligible: set[str] = set()
            for row in rows:
                task_id = row["id"]
                pairs = _queued_pairs(row)
                if pairs is None:
                    ineligible.add(task_id)
                    continue
                if conn.execute("SELECT 1 FROM cancellation_requests WHERE task_id = ?",
                                (task_id,)).fetchone():
                    _move(conn, task_id, "cancelled", "claim-next")
                    continue
                if task_id in skipped:
                    continue
                if _eligibility(conn, row, pairs, moment, manual=False):
                    ineligible.add(task_id)
                    if target == task_id:
                        target = None  # A deadline may have elapsed since drain-target selection.
                    continue
                access = _access_of(pairs, task_id, policy["enabled_reader_profiles"])
                if target and task_id != target:
                    waiting.append(dict(id=task_id, reason="drain_barrier"))
                    _note_wait(conn, task_id, access, "drain_barrier", policy, target=None)
                    continue
                reason = _admission(access, held, policy)
                if reason is None:
                    if _continuation_consume(conn, task_id):
                        ineligible.add(task_id)       # the deadline passed after the scan began
                        if target == task_id:
                            target = None
                        continue
                    _move(conn, task_id, "active", worker,
                          extra={"claimed_by": worker, "claimed_at": _now()},
                          continuation_admitted=True)
                    claimed = task_id
                    break
                waiting.append(dict(id=task_id, reason=reason))
                _note_wait(conn, task_id, access, reason, policy, target=target, held=held)
            # A wait only counts while the task stays eligible: dependencies, schedule or approval
            # that stopped holding reset its clock, whether or not this pass claimed something.
            # Tasks the pass never reached keep theirs.
            queued_now = {row["id"] for row in rows}
            for wait in conn.execute("SELECT task_id FROM claim_waits").fetchall():
                if wait[0] in ineligible or wait[0] not in queued_now:
                    conn.execute("DELETE FROM claim_waits WHERE task_id = ?", (wait[0],))
            token = (conn.execute("SELECT token FROM execution_reservations WHERE task_id = ?",
                                  (claimed,)).fetchone()[0] if claimed else None)
        return dict(task=self.task_get(claimed) if claimed else None, token=token, waiting=waiting)

    def task_release(self, task_id: str, worker: str, token: Optional[str] = None) -> None:
        """Give back a task this worker just claimed, when a hook blocked it. The
        reservation goes with it; a stale `token` is refused."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, claimed_by FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] != "active" or row["claimed_by"] != worker:
                raise TransitionRefused(
                    f"{task_id} is not claimed by {worker}")
            _check_token(conn, task_id, token)
            _move(conn, task_id, "queued", worker,
                  extra={"claimed_by": None, "claimed_at": None})

    def task_complete(self, task_id: str, *, actor: Optional[str] = None,
                      cancelled: bool = False, token: Optional[str] = None) -> str:
        """Finish an active task. Returns the status it landed in.

        A cancellation becomes `cancelled`. Otherwise the task is `completed`
        and, when it is recurring, either archived (the run cap is reached) or
        queued again for the next run. A recurring completion also closes the
        subtask batch (manifest, synthesis marker, saved plan, active
        authorizations) so the next occurrence starts clean. Child links stay.
        The whole sequence is one transaction. Resource hooks run before this,
        in the caller: a hook that fails should `task_fail` instead.
        """
        who = actor or ("cancel" if cancelled else "complete")
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] != "active":
                raise TransitionRefused(f"{task_id} is {row['status']}, not active")
            _check_token(conn, task_id, token)
            if cancelled:
                _move(conn, task_id, "cancelled", who)
                return "cancelled"
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _move(conn, task_id, "completed", who, fields={"completed_at": stamp})
            pairs = json.loads(conn.execute(
                "SELECT frontmatter FROM tasks WHERE id = ?", (task_id,)).fetchone()[0])
            if str(_field(pairs, "recurring") or "").lower() != "true":
                return "completed"
            try:
                count = int(_field(pairs, "recurring_run_count") or "0") + 1
            except ValueError:
                count = 1
            try:
                cap = int(_field(pairs, "recurring_max_runs") or "0")
            except ValueError:
                cap = 0
            fields = {"recurring_run_count": str(count)}
            active = _active_authorizations(conn, task_id)
            plan = conn.execute("SELECT 1 FROM subtask_plans WHERE parent_id = ?", (task_id,)).fetchone()
            # Only a batch this occurrence actually ran is closed. A recurring task may
            # carry generated sections, including `## Subtask results`, without being a parent.
            closing = bool(_batch_open(pairs) or _synthesis_started(pairs) or active or plan)
            if closing:
                _retire_subtask_batch(conn, task_id, pairs, count)

            def _closed_body(body: str) -> str:
                return _without_subtask_results(body)

            drop = ("subtask_ids", "subtask_synthesis_started") if closing else ()
            rewrite = _closed_body if closing else None
            if cap > 0 and count >= cap:
                _move(conn, task_id, "archived", who, fields=fields, drop=drop,
                      rewrite_body=rewrite)
                return "archived"
            _move(conn, task_id, "queued", who, fields=fields, drop=drop,
                  rewrite_body=rewrite)
            return "queued"

    def task_fail(self, task_id: str, suffix: str, *, actor: Optional[str] = None,
                  fields: Optional[dict] = None, token: Optional[str] = None) -> str:
        """Move a task to error and append `suffix` to its body, together.
        Returns the run that failed (read in the same transaction), so a notice is bound to it. The code
        of this failure is stored with the run (`failure_code`), or dropped when the failure has none:
        a notice never reads a code that belongs to an earlier attempt."""
        def rewrite(body: str) -> str:
            text = body.rstrip("\n")
            extra = suffix.strip("\n")
            return (text + "\n\n" + extra + "\n") if extra else body

        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] == "active":
                _check_token(conn, task_id, token)
            elif token:
                # The execution that token belonged to is over (the task finished, or went back
                # to the queue for its next run): it cannot fail what it no longer owns.
                raise StaleToken(f"{task_id} is {row['status']}: that execution token has ended")
            codes = re.findall(r"^- error_code:[ \t]*([a-z][a-z0-9_]{0,39})[ \t]*$", suffix, re.MULTILINE)
            merged = dict(fields or {})
            if codes:
                merged["failure_code"] = codes[-1]
            _move(conn, task_id, "error", actor or "fail", rewrite_body=rewrite, fields=merged,
                  drop=() if codes else ("failure_code",))
            pairs = json.loads(conn.execute("SELECT frontmatter FROM tasks WHERE id = ?",
                                            (task_id,)).fetchone()["frontmatter"])
            return _field(pairs, "notify_run") or ""

    def continuation_fail_broken(self, task_id: str) -> Optional[tuple]:
        """An active member whose binding broke after admission can never run: move it to error so it
        stops holding capacity until its lease runs out. Returns (stable code, run that failed), the run
        being what a failure notice is bound to, or None when the task is not an active member with a
        broken binding (nothing changes)."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None or row["status"] != "active":
                return None
            code = _continuation_reason(conn, task_id, "active", json.loads(row["frontmatter"]),
                                        row["body"], stage="run")
            if not code:
                return None
            suffix = ("## Execution Error\n- provider_attempted: unknown\n"
                      f"- error_code: {code}\n- error: the continuation binding broke after admission; "
                      "it was not run again\n")
            _move(conn, task_id, "error", "continuation_broken",
                  rewrite_body=lambda body: body.rstrip("\n") + "\n\n" + suffix.strip("\n") + "\n",
                  fields={"failure_code": code})
            _audit(conn, "continuation_broken", task_id=task_id, code=code)
            failed = json.loads(conn.execute("SELECT frontmatter FROM tasks WHERE id = ?",
                                             (task_id,)).fetchone()["frontmatter"])
            return code, _field(failed, "notify_run") or ""

    def task_await(self, task_id: str, child_ids: Iterable[str],
                   token: Optional[str] = None) -> None:
        """Park an active parent until the named children are terminal."""
        seen: list[str] = []
        for child in child_ids:
            if child and child not in seen:
                seen.append(child)
        if not seen:
            raise StateError("awaiting subtasks needs at least one child id")
        quoted = json.dumps(",".join(seen), ensure_ascii=False)
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] != "active":
                raise TransitionRefused(f"{task_id} is {row['status']}, not active")
            _check_token(conn, task_id, token)
            _move(conn, task_id, "queued", "await",
                  fields={"blocked_by_task_ids": quoted})

    def task_link(self, parent_id: str, child_id: str, subtask_key: Optional[str] = None) -> None:
        with _transaction(self.conn) as conn:
            conn.execute("INSERT OR REPLACE INTO task_links (parent_id, child_id, subtask_key) "
                         "VALUES (?, ?, ?)", (parent_id, child_id, subtask_key))

    def subtask_plan_import_text(self, parent_id: str, text: str) -> None:
        """The children a parent declared, stored as the JSON text it was."""
        json.loads(text)
        with _transaction(self.conn) as conn:
            conn.execute("INSERT OR REPLACE INTO subtask_plans (parent_id, plan) VALUES (?, ?)",
                         (parent_id, text))

    def subtask_plan_text(self, parent_id: str) -> Optional[str]:
        row = self.conn.execute("SELECT plan FROM subtask_plans WHERE parent_id = ?",
                                (parent_id,)).fetchone()
        return row[0] if row else None

    def subtask_plan_parents(self) -> list[str]:
        return [r[0] for r in self.conn.execute("SELECT parent_id FROM subtask_plans ORDER BY parent_id")]

    def cancellation_request(self, task_id: str) -> None:
        with _transaction(self.conn) as conn:
            conn.execute("INSERT OR IGNORE INTO cancellation_requests (task_id, requested_at) "
                         "VALUES (?, ?)", (task_id, _now()))

    def cancellation_requested(self, task_id: str) -> bool:
        if self.conn.execute("SELECT 1 FROM cancellation_requests WHERE task_id = ?",
                             (task_id,)).fetchone() is not None:
            return True
        derived = self.conn.execute("SELECT 1 FROM task_authorizations WHERE task_id = ?",
                                    (task_id,)).fetchone()
        if derived:
            task = self.task_get(task_id)
            return bool(_provenance_problem(self.conn, task_id)
                        or not task or approval_state(task["frontmatter"], task["body"]))
        return False

    def cancellation_ids(self) -> list[str]:
        """Explicit requests plus active derived executions whose authority was withdrawn."""
        ids = {r[0] for r in self.conn.execute("SELECT task_id FROM cancellation_requests")}
        for row in self.conn.execute("SELECT a.task_id FROM task_authorizations a JOIN tasks t "
                                     "ON t.id = a.task_id WHERE t.status = 'active'"):
            if self.cancellation_requested(row[0]):
                ids.add(row[0])
        return sorted(ids)

    def task_children(self, parent_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT child_id, subtask_key FROM task_links WHERE parent_id = ? ORDER BY child_id",
            (parent_id,))]

    # -- reservations ------------------------------------------------------

    def reservations(self) -> list[dict]:
        """Every reservation with what it holds. Active tasks that have none (they predate
        reservations) are listed with `token: None` and count as exclusive."""
        out = []
        for row in self.conn.execute("SELECT * FROM execution_reservations ORDER BY claimed_at, task_id"):
            item = dict(row)
            lifecycle = self.conn.execute("SELECT * FROM execution_lifecycle WHERE token = ?",
                                          (row["token"],)).fetchone()
            item["phase"] = "ending" if lifecycle and lifecycle["ending_at"] else "running"
            item["pgids"] = [g[0] for g in self.conn.execute(
                "SELECT pgid FROM execution_groups WHERE token = ? ORDER BY pgid", (row["token"],))]
            item["scopes"] = [dict(path=r[0], mode=r[1]) for r in self.conn.execute(
                "SELECT path, mode FROM reservation_scopes WHERE token = ? ORDER BY path, mode",
                (row["token"],))]
            item["resources"] = [r[0] for r in self.conn.execute(
                "SELECT name FROM reservation_resources WHERE token = ? ORDER BY name", (row["token"],))]
            out.append(item)
        for row in self.conn.execute("SELECT id FROM tasks WHERE status = 'active' AND id NOT IN "
                                     "(SELECT task_id FROM execution_reservations) ORDER BY id"):
            out.append(dict(token=None, task_id=row[0], access_class="exclusive", scopes=[],
                            resources=[], legacy_active=True))
        return out

    def reservation_for(self, task_id: str) -> Optional[dict]:
        return next((r for r in self.reservations() if r["task_id"] == task_id), None)

    def reservation_attach(self, task_id: str, token: str, *, pid: Optional[int] = None) -> None:
        """The executor says it owns this reservation: its pid and start time are what a
        later recovery checks before it decides the owner is gone."""
        pid = os.getpid() if pid is None else int(pid)
        with _transaction(self.conn) as conn:
            self._require_reserved(conn, task_id, token)
            conn.execute("INSERT OR IGNORE INTO execution_groups VALUES (?, ?)",
                         (token, _process_group(pid)))
            conn.execute("UPDATE execution_reservations SET owner_pid = ?, owner_started = ?, "
                         "heartbeat_at = ?, lease_expires_at = ?, handoff = 0 WHERE task_id = ?",
                         (pid, _process_identity(pid), _now(), _lease_expiry(), task_id))

    def reservation_heartbeat(self, task_id: str, token: str) -> None:
        with _transaction(self.conn) as conn:
            self._require_reserved(conn, task_id, token)
            conn.execute("UPDATE execution_reservations SET heartbeat_at = ?, lease_expires_at = ? "
                         "WHERE task_id = ?", (_now(), _lease_expiry(), task_id))

    @staticmethod
    def _require_reserved(conn, task_id: str, token: Optional[str]) -> None:
        if conn.execute("SELECT 1 FROM execution_reservations WHERE task_id = ?",
                        (task_id,)).fetchone() is None:
            raise StaleToken(f"{task_id} holds no reservation")
        _check_token(conn, task_id, token)

    def reservation_finish(self, task_id: str, token: str, *,
                           identity: Callable = _process_identity,
                           groups: Callable = _group_members) -> dict:
        """Release an ending execution only after owner identity and every recorded group
        are proved gone. Never signals a process and never reruns the completed work."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT r.*, l.ending_at "
                               "FROM execution_reservations r LEFT JOIN execution_lifecycle l "
                               "ON l.token = r.token WHERE r.task_id = ?", (task_id,)).fetchone()
            if row is None or row["token"] != token:
                raise StaleToken(f"{task_id}: that execution token is not current")
            if not row["ending_at"]:
                return dict(released=False, reason="not_ending")
            try:
                owner = identity(row["owner_pid"]) if row["owner_pid"] else None
                if owner and (not row["owner_started"] or owner == row["owner_started"]):
                    return dict(released=False, reason="owner_alive")
                pgids = {g[0] for g in conn.execute(
                    "SELECT pgid FROM execution_groups WHERE token = ?", (token,))}
                for hold in _cleanup_holds_read(conn):
                    if hold.get("task_id") == task_id:
                        if hold.get("unreadable"):
                            return dict(released=False, reason="cleanup_unverifiable")
                        pgids.update(hold.get("pgids") or [])
                if not pgids or any(groups(g) != [] for g in pgids):
                    return dict(released=False, reason="cleanup_unverifiable")
            except IdentityUnknown:
                return dict(released=False, reason="owner_unverifiable")
            conn.execute("DELETE FROM execution_reservations WHERE token = ?", (token,))
            conn.execute("DELETE FROM execution_cleanup_holds WHERE task_id = ?", (task_id,))
            _audit(conn, "execution_released", task_id=task_id, token=token,
                   pgids=sorted(pgids), reason="process_groups_gone")
            return dict(released=True, reason=None)

    def task_adopt(self, task_id: str, worker: str, *,
                   identity: Callable[[int], Optional[str]] = _process_identity,
                   groups: Optional[Callable] = None) -> dict:
        """Take over an active task nobody is running, with a new token.

        Allowed only when the previous owner cannot be running it: a manual activation no
        executor has attached to yet, or a lease that expired whose recorded process is gone
        (or is no longer the process that started). A lease that expired with its process
        still alive is not adoptable: it is reported as `owner_alive` and left alone. An
        active task that predates reservations has no owner to wait for. The old token stops
        working the moment this commits.
        """
        groups = groups or _group_members
        ending = self.reservation_for(task_id)
        if ending and ending.get("phase") == "ending":
            result = self.reservation_finish(task_id, ending["token"], identity=identity, groups=groups)
            return dict(adopted=False, released=result["released"],
                        reason="ending_released" if result["released"] else result["reason"])
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?",
                               (task_id,)).fetchone()
            if row is None:
                raise TransitionRefused(f"no task {task_id}")
            if row["status"] != "active":
                return dict(adopted=False, reason="not_active")
            if maintenance_state(self.root) is not None:
                return dict(adopted=False, reason="maintenance")
            # Adoption continues the SAME admitted execution; it can never be the first admission.
            blocked = _continuation_reason(conn, task_id, "active", json.loads(row["frontmatter"]),
                                           row["body"], stage="run")
            if blocked:
                return dict(adopted=False, reason=blocked)
            res = conn.execute("SELECT * FROM execution_reservations WHERE task_id = ?",
                               (task_id,)).fetchone()
            token = uuid.uuid4().hex
            if res is None:
                pairs = json.loads(row["frontmatter"])
                policy = _policy_row(conn)
                access = _access_of(pairs, task_id, policy["enabled_reader_profiles"])
                if access.invalid:
                    return dict(adopted=False, reason="access_policy_invalid")
                reason = _admission(access, _occupancy(conn, ignore_task=task_id), policy)
                if reason:
                    return dict(adopted=False, reason=reason)
                _reserve_with(conn, task_id, pairs, worker, token, handoff=False)
            else:
                unattached = bool(res["handoff"]) and res["owner_pid"] is None
                expired = _epoch(res["lease_expires_at"]) <= time.time()
                if not unattached:
                    if not expired:
                        return dict(adopted=False, reason="lease_valid")
                    if res["owner_pid"] is not None:
                        try:
                            alive = identity(res["owner_pid"])
                        except IdentityUnknown:
                            return dict(adopted=False, reason="owner_unverifiable")
                        if alive and (res["owner_started"] is None or alive == res["owner_started"]):
                            return dict(adopted=False, reason="owner_alive")
                pgids = {g[0] for g in conn.execute("SELECT pgid FROM execution_groups WHERE token = ?",
                                                  (res["token"],))}
                for hold in _cleanup_holds_read(conn):
                    if hold.get("task_id") == task_id:
                        if hold.get("unreadable"):
                            return dict(adopted=False, reason="cleanup_unverifiable")
                        pgids.update(hold.get("pgids") or [])
                if (res["owner_pid"] is not None and not pgids) or any(groups(g) != [] for g in pgids):
                    return dict(adopted=False, reason="cleanup_unverifiable")
                # The old owner is proved gone above. Preserve its evidence, but release
                # the one-live-attempt guard so the adopting worker can invoke the CLI.
                conn.execute("UPDATE token_attempts SET status = 'failed', finished_at = ?, "
                             "capture_error = COALESCE(capture_error, 'owner_lost') "
                             "WHERE execution_id = ? AND finished_at IS NULL",
                             (_now(), res["execution_id"]))
                conn.execute("DELETE FROM execution_lifecycle WHERE token = ?", (res["token"],))
                conn.execute("DELETE FROM execution_groups WHERE token = ?", (res["token"],))
                conn.execute("UPDATE execution_reservations SET token = ?, worker = ?, handoff = 0, "
                             "owner_pid = NULL, owner_started = NULL, heartbeat_at = ?, "
                             "lease_expires_at = ? WHERE task_id = ?",
                             (token, worker, _now(), _lease_expiry(), task_id))
            conn.execute("UPDATE tasks SET claimed_by = ? WHERE id = ?", (worker, task_id))
            _audit(conn, "task_adopted", task_id=task_id, worker=worker,
                   previous_token_ended=res is not None)
        return dict(adopted=True, reason=None, token=token)

    # -- execution policy --------------------------------------------------

    def async_policy(self) -> dict:
        """The applied configuration: what every claim reads, in its own transaction."""
        return _policy_row(self.conn)

    def async_policy_propose(self, build, *, expected_digest: Optional[str] = None, **audit) -> tuple:
        """Compute the next proposal from the policy in force, check it, publish the file and audit it,
        all under one write transaction, so an apply cannot slip in between the check and the file.
        `build(policy)` returns the normalized document; with `expected_digest` it must match."""
        published = None
        try:
            with _transaction(self.conn) as conn:
                normalized = build(_policy_row(conn))
                digest = policy_digest(normalized)
                if expected_digest is not None and digest != expected_digest:
                    raise ProposalChanged("the applied policy changed after the proposal was shown; "
                                          "nothing was written")
                # Audit first, file last, COMMIT after: a failure before the file leaves the old one and
                # no audit row; only a failed COMMIT can leave a published file, and that is reported.
                _audit(conn, "async_policy_proposed", revision=normalized["revision"], digest=digest, **audit)
                path = write_proposal(normalized, self.root)
                published = (path, normalized["revision"])
        except Exception as exc:
            if published is not None:
                raise ProposalPublishedUnaudited(published[0], published[1], exc) from exc
            raise
        return normalized, path, digest

    def async_policy_apply(self, document: Any = None, *, actor: Optional[str] = None,
                           expected_digest: Optional[str] = None, expected_base_revision: Optional[int] = None,
                           expected_revision: Optional[int] = None,
                           channel: Optional[str] = None, tty: Optional[str] = None,
                           user: Optional[str] = None) -> dict:
        """Apply a validated revision to the runtime's policy, in one transaction. A
        proposal that does not validate is refused and the applied one stays. With
        `expected_digest` the document must be exactly the one that was approved; with
        `expected_base_revision` the policy in force must still be the one the approver saw. Without a
        `document`, the proposal file is read here, under the same write lock that publishes it, and must
        be revision `expected_revision`."""
        with _transaction(self.conn) as conn:
            current = _policy_row(conn)
            if document is None:
                proposal = read_proposal(self.root)
                if not proposal["present"]:
                    raise ProposalMissing("there is no proposal file")
                document = proposal["document"]
                if not isinstance(document, dict) or document.get("revision") != expected_revision:
                    raise ProposalChanged("the proposal file is not the revision that was approved")
            if expected_base_revision is not None and current["revision"] != expected_base_revision:
                raise ProposalChanged(f"the applied policy changed from revision {expected_base_revision} "
                                      f"to {current['revision']} after it was shown; nothing was applied")
            normalized = validate_policy_document(document, current["revision"])
            digest = policy_digest(normalized)
            if expected_digest is not None and digest != expected_digest:
                raise ProposalChanged("the proposal is not the one that was approved "
                                      "(its digest changed); nothing was applied")
            conn.execute(
                "UPDATE async_policy SET revision = ?, global_capacity = ?, provider_capacity = ?, "
                "exclusive_wait_seconds = ?, enabled_reader_profiles = ?, applied_at = ?, "
                "applied_by = ?, proposal_digest = ? WHERE id = 1",
                (normalized["revision"], normalized["global_capacity"],
                 json.dumps(normalized["provider_capacity"], sort_keys=True),
                 normalized["exclusive_wait_seconds"],
                 json.dumps(normalized["enabled_reader_profiles"]), _now(), actor, digest))
            _audit(conn, "async_policy_applied", actor=actor, revision=normalized["revision"],
                   previous_revision=current["revision"],
                   global_capacity=normalized["global_capacity"],
                   previous_global_capacity=current["global_capacity"], digest=digest,
                   **{key: value for key, value in dict(channel=channel, tty=tty, user=user).items() if value})
            applied = _policy_row(conn)
        return dict(applied, digest=digest)

    def async_policy_status(self) -> dict:
        """Applied revision, the proposal file and what would change. Reads only."""
        applied = self.async_policy()
        proposal = read_proposal(self.root)
        status = dict(applied=applied, proposal=dict(present=proposal["present"],
                                                    path=proposal["path"], error=proposal["error"]),
                      pending=False, differences={}, applies=False)
        document = proposal["document"]
        if document is None:
            return status
        try:
            normalized = validate_policy_document(document, applied["revision"])
            status["applies"] = True
            status["proposal"]["digest"] = policy_digest(normalized)
        except PolicyInvalid as exc:
            status["proposal"]["error"] = str(exc)
            normalized = None
        if isinstance(document, dict):
            for key in ("global_capacity", "provider_capacity", "exclusive_wait_seconds",
                        "enabled_reader_profiles"):
                if key in document and document[key] != applied[key]:
                    status["differences"][key] = dict(applied=applied[key], proposed=document[key])
            status["pending"] = bool(status["differences"]) or (
                _is_int(document.get("revision")) and document["revision"] > applied["revision"])
        return status

    def queue_waits(self, now: Optional[datetime] = None) -> list[dict]:
        """Why each queued task is not running yet, in claim order: `{id, reason}` where `reason`
        is what a claim would answer now (`blocked_by_dependency`, `global_capacity`,
        `provider_capacity`, `scope_conflict`, `resource:<name>`, `exclusive_needs_idle`,
        `blocked_by_exclusive`, `drain_barrier`, `maintenance`, ...) or None when it would start on
        the next pass. Reads only: nothing is claimed, stamped or audited, so a read session may
        ask it (the console does)."""
        moment = now or _wait_now()
        conn = self.conn
        if maintenance_state(self.root) is not None:
            return [dict(id=row["id"], reason="maintenance") for row in conn.execute(
                "SELECT id FROM tasks WHERE status = 'queued' ORDER BY created, id")]
        policy = _policy_row(conn)
        held = _occupancy(conn)
        target = _drain_target(conn, policy, moment)
        rows = list(conn.execute("SELECT id, status, priority, created, frontmatter, body, row_version "
                                 "FROM tasks WHERE status = 'queued'"))
        rows.sort(key=_claim_order)
        out = []
        for row in rows:
            task_id = row["id"]
            pairs = _queued_pairs(row)
            if pairs is None:
                out.append(dict(id=task_id, reason="task_unreadable"))
                continue
            # The claim's own rules (cancellation, dependencies, recurrence, schedule, approval,
            # provenance, access), without recording anything: a change to a claim criterion
            # changes this answer with it.
            reason = _eligibility(conn, row, pairs, moment, manual=False, record=False)
            if reason is None:
                access = _access_of(pairs, task_id, policy["enabled_reader_profiles"])
                if target and task_id != target:
                    reason = "drain_barrier"
                else:
                    reason = _admission(access, held, policy)
                    if reason is None:
                        held = held + [access]       # it would start: the next one is judged beside it
            item = dict(id=task_id, reason=reason)
            if reason == "awaiting_approval":
                wait = _wait_info(conn, task_id, pairs, moment.timestamp())
                item.update(since=wait["since"], expires_at=wait["expires_at"])
                if wait["expired"]:
                    item["reason"] = "approval_wait_expired"
            out.append(item)
        return out

    def _approval_wait_for_row(self, row, moment: float) -> Optional[dict]:
        if row["status"] != "queued":
            return None
        try:
            pairs = json.loads(row["frontmatter"])
        except json.JSONDecodeError:
            return None  # tasks_unapproved reports unreadable records as missing approval.
        if not needs_run_authorization(pairs) or approval_state(pairs, row["body"]) is not None:
            return None
        return _wait_info(self.conn, row["id"], pairs, moment)

    def approval_wait(self, task_id: str) -> Optional[dict]:
        """`{since, expires_at}` of a queued task that waits for `task.authorize_run`, else None."""
        wait = self.run_authorization_wait(task_id)
        return dict(since=wait["since"], expires_at=wait["expires_at"]) if wait else None

    def run_authorization_wait(self, task_id: str) -> Optional[dict]:
        """Current wait and its expiry state, including elapsed waits the worker has yet to retire."""
        row = self.conn.execute(
            "SELECT id, status, frontmatter, body FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return self._approval_wait_for_row(row, _wait_now().timestamp()) if row else None

    def run_authorization_waits(self) -> list[dict]:
        """Project the wait for each queued task with valid approval that still needs run consent."""
        moment = _wait_now().timestamp()
        rows = self.conn.execute(
            "SELECT id, status, title, frontmatter, body FROM tasks WHERE status = 'queued' ORDER BY created, id")
        pending = []
        for row in rows:
            wait = self._approval_wait_for_row(row, moment)
            if wait is not None:
                pending.append(dict(task_id=row["id"], title=row["title"], **wait))
        return pending

    SHORT_ID_MIN = 8

    def task_short_id(self, task_id: str) -> str:
        """The shortest prefix of a task id (at least 8 characters) that no other task shares, so a person who
        reads it on a phone can name the task without ambiguity. The whole id when it is shorter."""
        if self.task_get(task_id) is None:
            raise StateError(f"no task {task_id}")
        for size in range(self.SHORT_ID_MIN, len(task_id)):
            clash = self.conn.execute(
                "SELECT 1 FROM tasks WHERE id != ? AND substr(id, 1, ?) = ? LIMIT 1",
                (task_id, size, task_id[:size])).fetchone()
            if not clash:
                return task_id[:size]
        return task_id

    # A notice is taken when its `approval_notice` row exists and no later `approval_notice_released` names it.
    _TAKEN = ("EXISTS (SELECT 1 FROM audit n WHERE n.event = 'approval_notice' AND json_extract(n.row, '$.ref') = {ref} "
              "AND NOT EXISTS (SELECT 1 FROM audit r WHERE r.event = 'approval_notice_released' "
              "AND json_extract(r.row, '$.ref') = {ref} AND r.seq > n.seq))")

    # Both queries below read a window of the audit index (event, time) one row at a time: no sort of the
    # history, no full read. The window is the margin of time the audit clock may have gone back; inside it
    # the row number decides everything, so a clock that went back never changes which notice comes next.
    _NOTICE_NEWEST_FIRST = ("SELECT seq, ts, row FROM audit WHERE event = 'approval_notice' "
                            "ORDER BY ts DESC, seq DESC")           # the order of the index audit_event(event, ts)
    _NOTICE_PENDING = "SELECT seq, row FROM audit WHERE event = ? AND ts >= ? AND seq > ?"
    _NOTICE_CLOCK_MARGIN = 86400        # seconds the audit clock may have gone back

    @staticmethod
    def _before(stamp: str, seconds: int) -> str:
        return datetime.fromtimestamp(_epoch(stamp) - seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _notice_cursor(self) -> tuple[int, str]:
        """The `audit` row (seq and time) of the last notice taken and not given back, or `(0, "")`: the
        highest row number among the notices taken in the day that ends at the newest of them still taken.
        Notices given back are skipped however old the one still taken is (only the newest taken one can be
        given back, so there are few). Rows are read one at a time, newest first, so neither the time nor the
        memory grows with the audit."""
        best, anchor = (0, ""), ""
        cursor = self.conn.execute(self._NOTICE_NEWEST_FIRST)
        try:
            for seq, at, row in cursor:
                # The window opens at the first notice still taken, however old: the ones given back before it
                # are skipped without limit (there are few), and only then does the clock margin apply.
                if anchor and at < self._before(anchor, self._NOTICE_CLOCK_MARGIN):
                    break
                ref = int(json.loads(row)["ref"])
                if ref > best[0] and not self.conn.execute(
                        "SELECT 1 FROM audit WHERE event = 'approval_notice_released' AND seq > ? "
                        "AND json_extract(row, '$.ref') = ?", (seq, ref)).fetchone():
                    noticed = self.conn.execute("SELECT ts FROM audit WHERE seq = ?", (ref,)).fetchone()
                    best = (ref, noticed[0] if noticed else "")
                    anchor = anchor or at
        finally:
            cursor.close()
        return best

    def approval_notices(self, limit: int = 20) -> list[dict]:
        """Waits and expiries in `audit` that nobody has been told about yet, oldest first: every row after
        the last notice taken. Audit rows are written inside serialized transactions, so their order is the
        order they committed in, and a row never lands behind a notice that was taken after it. Each event is
        read as the window of the index from one clock margin before the cursor's time, and the rows are put
        in row-number order before the limit is applied."""
        ref, at = self._notice_cursor()
        floor = self._before(at, self._NOTICE_CLOCK_MARGIN) if at else ""
        found = []
        for event in _NOTICE_EVENTS:
            found += self.conn.execute(self._NOTICE_PENDING, (event, floor, ref)).fetchall()
        found.sort(key=lambda r: r["seq"])
        return [dict(ref=r["seq"], **json.loads(r["row"])) for r in found[:limit]]

    def approval_notice_claim(self, ref: int) -> Optional[dict]:
        """Take the one notice for an `audit` row before sending it: a second caller gets None, so a
        notice is sent at most once. A wait that is already over (authorized, edited, cancelled) is
        marked and not announced. Returns `{task_id, kind, title}` or None."""
        with _transaction(self.conn) as conn:
            event = conn.execute("SELECT row FROM audit WHERE seq = ?", (ref,)).fetchone()
            if event is None or conn.execute(
                    "SELECT " + self._TAKEN.format(ref="?"), (ref, ref)).fetchone()[0]:
                return None
            data = json.loads(event[0])
            if data.get("event") not in _NOTICE_EVENTS:
                return None
            task = conn.execute("SELECT title, status, frontmatter FROM tasks WHERE id = ?",
                                (data.get("task_id"),)).fetchone()
            kind = "waiting" if data["event"] == "awaiting_approval" else "expired"
            current = False
            if task is not None:
                pairs = json.loads(task["frontmatter"])
                same = _wait_ref(pairs)[0::2] == (data.get("digest", ""), data.get("approval", ""))
                if kind == "waiting":
                    current = (task["status"] == "queued" and needs_run_authorization(pairs)
                               and _wait_ref(pairs) == (data.get("digest", ""), data.get("occurrence", ""),
                                                        data.get("approval", "")))
                elif data.get("outcome") == "returned_to_draft":
                    current = task["status"] == "draft"          # approved again since: it is no longer true
                else:                                            # a skipped occurrence: still waiting on that approval
                    current = task["status"] == "queued" and same and needs_run_authorization(pairs)
            _audit(conn, "approval_notice", ref=ref, task_id=data.get("task_id"), kind=kind,
                   skipped=not current)
            return (dict(task_id=data["task_id"], kind=kind, title=task["title"], outcome=data.get("outcome"))
                    if current else None)

    def approval_notice_release(self, ref: int) -> None:
        """Give a notice back: it was taken but nothing was started (the supervisor was leaving), so
        the next supervisor sends it. A notice whose send began is never released."""
        with _transaction(self.conn) as conn:
            _audit(conn, "approval_notice_released", ref=ref)

    def approval_notice_result(self, ref: int, sent: bool, reason: Optional[str] = None) -> None:
        with _transaction(self.conn) as conn:
            _audit(conn, "approval_notice_result", ref=ref, sent=bool(sent), reason=reason)

    # -- provenance of a derived authorization -------------------------------

    def authorization_record(self, child_id: str, parent_id: str, child_key: str, *,
                             parent_digest: str, manifest_digest: str) -> bool:
        """Record that `child_id` was authorized by `parent_id`'s approved definition.
        The same record again is a no-op (True means it was written now); another manifest
        for the same parent and key is refused."""
        with _transaction(self.conn) as conn:
            return _record_authorization(conn, child_id, parent_id, child_key,
                                         parent_digest, manifest_digest)

    def execution_snapshot(self, task_id: str, token: str, profile=None) -> dict:
        """Validate ID/token/approval together before a restricted router can load context."""
        with _transaction(self.conn) as conn:
            return _execution_snapshot(conn, task_id, token, profile)

    def task_reprepare(self, task_id: str, token: str, reason: str) -> None:
        """Give back the exact claim and withdraw approval after invalid review inputs."""
        with _transaction(self.conn) as conn:
            reservation = conn.execute("SELECT token FROM execution_reservations WHERE task_id = ?",
                                       (task_id,)).fetchone()
            if not reservation or not token or reservation[0] != token:
                raise StaleToken("execution identity is not current")
            row = conn.execute("SELECT status, frontmatter, body FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row or row["status"] != "active":
                raise StaleToken("execution is no longer active")
            pairs = json.loads(row["frontmatter"])
            self._withdraw_approval(conn, task_id, pairs, reason, "review-preparation")
            boundary = _record_boundary(pairs, row["body"])
            _move(conn, task_id, "queued", "review-preparation",
                  extra={"claimed_by": None, "claimed_at": None})
            _move(conn, task_id, "draft", "review-preparation", drop=APPROVAL_KEYS,
                  fields={BOUNDARY_KEY: boundary} if boundary else None)
            _audit(conn, "review_preparation_required", task_id=task_id, reason=reason)

    def synthesis_begin(self, parent_id: str, *, token: str) -> bool:
        """One synthesis attempt per approved batch. A crash is uncertain, never retried silently."""
        with _transaction(self.conn) as conn:
            _execution_snapshot(conn, parent_id, token)
            task = conn.execute("SELECT frontmatter, body FROM tasks WHERE id = ?", (parent_id,)).fetchone()
            pairs = json.loads(task["frontmatter"])
            rows = list(conn.execute("SELECT t.id, t.status FROM task_links l JOIN tasks t "
                                     "ON t.id = l.child_id WHERE l.parent_id = ? ORDER BY t.id", (parent_id,)))
            manifest_ids = [child_id for _key, child_id in _subtask_manifest(pairs)]
            if manifest_ids:
                # Historical links from earlier occurrences stay; only this batch is synthesized.
                by_id = {row["id"]: row for row in rows}
                if any(child_id not in by_id for child_id in manifest_ids):
                    return False
                rows = [by_id[child_id] for child_id in manifest_ids]
            if not rows or any(row["status"] not in TERMINAL_STATUSES for row in rows):
                return False
            if _synthesis_started(pairs):
                return False
            _set_pair(pairs, "subtask_synthesis_started", " " + json.dumps(_now()))
            _write_task(conn, parent_id, "active", pairs, task["body"], insert=False)
            _audit(conn, "subtask_synthesis_started", task_id=parent_id,
                   children=[dict(row) for row in rows])
            return True

    def materialize_children(self, parent_id: str, declarations: list[dict], *, token: str) -> list[dict]:
        """Atomically materialize only exact approved templates and immutable envelopes.

        A batch catalog is version 1 with `reviews`: entries {key, manifest,
        review_input_digest}. A template's inputs is exactly [that envelope digest].
        No provider-selected data is approved here. Retry never rewrites a child.
        """
        try:
            with _transaction(self.conn) as conn:
                snapshot = _execution_snapshot(conn, parent_id, token)
                fields = snapshot["fields"]
                policy = parse_subtask_policy(fields["subtask_policy"])
                if not policy or not isinstance(declarations, list) or not 1 <= len(declarations) <= policy["max_children"]:
                    raise StateError("subtask_authorization_required")
                if any(fields[key] != policy[key] for key in ("object", "scope", "effect")):
                    raise StateError("subtask_authorization_required")
                if policy["version"] == 2:
                    return self._materialize_writing_children(conn, parent_id, snapshot, declarations)
                if policy["max_access"]["mode"] != "read":
                    raise StateError("subtask_authorization_required")
                catalog = json.loads(fields["review_input_manifest"] or "null")
                if (not isinstance(catalog, dict) or set(catalog) != {"version", "reviews"}
                        or not _is_int(catalog["version"]) or catalog["version"] != 1
                        or not isinstance(catalog["reviews"], list)
                        or _manifest_digest(catalog) != fields["review_input_digest"]):
                    raise StateError("subtask_authorization_required")
                reviews = {}
                templates = {t["key"]: t for t in policy["templates"]}
                for entry in catalog["reviews"]:
                    if (set(entry) != {"key", "manifest", "review_input_digest"}
                            or entry["key"] in reviews or entry["key"] not in templates):
                        raise StateError("subtask_authorization_required")
                    manifest = entry["manifest"]
                    if (not isinstance(manifest, dict)
                            or set(manifest) != {"composition", "execution_profile", "provider", "model",
                                                "system_prompt", "user_prompt", "sources", "context_budget"}
                            or manifest["provider"] not in VERIFIED_PROFILES.get(manifest["execution_profile"], frozenset())
                            or manifest["composition"] != {"text_only_review_v1": "review_envelope_v1",
                                "repository_readonly_v1": "repository_snapshot_v1"}.get(manifest["execution_profile"])
                            or _manifest_digest(manifest) != entry["review_input_digest"]):
                        raise StateError("subtask_authorization_required")
                    template = templates[entry["key"]]
                    if (template["inputs"] != [entry["review_input_digest"]]
                            or json.loads(manifest["user_prompt"])["instructions"] != template["instructions"]
                            or manifest["provider"] not in policy["providers"]):
                        raise StateError("subtask_authorization_required")
                    reviews[entry["key"]] = entry
                selected = []
                used = set()
                for declaration in declarations:
                    if set(declaration) - {"title", "body", "provider"}:
                        raise StateError("subtask_authorization_required")
                    matches = [t for t in templates.values() if t["title"] == declaration.get("title")
                               and t["instructions"] == declaration.get("body")]
                    if len(matches) != 1:
                        raise StateError("subtask_authorization_required")
                    key = matches[0]["key"]
                    if key in used or key not in reviews:
                        raise StateError("subtask_authorization_required")
                    used.add(key)
                    entry = reviews[key]
                    if (declaration.get("provider") or entry["manifest"]["provider"]) != entry["manifest"]["provider"]:
                        raise StateError("subtask_authorization_required")
                    selected.append((key, matches[0], entry))
                if used != set(reviews):
                    raise StateError("subtask_authorization_required")
                existing = _active_authorizations(conn, parent_id)
                if len(set(existing) | used) > policy["max_children"]:
                    raise StateError("subtask_authorization_required")
                result = []
                for key, template, entry in selected:
                    if key in existing:
                        old = existing[key]
                        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (old["task_id"],)).fetchone()
                        if (old["parent_digest"] != snapshot["digest"]
                                or old["manifest_digest"] != fields["review_input_digest"]
                                or approval_state(json.loads(task["frontmatter"]), task["body"])):
                            raise StateError("subtask_authorization_required")
                        result.append(dict(key=key, id=old["task_id"]))
                        continue
                    child_id = str(uuid.uuid4())
                    values = dict(id=child_id, title=template["title"], status="queued", created=_now(),
                                  parent_task_id=parent_id, subtask_key=key, priority=fields["priority"] or "normal",
                                  provider=entry["manifest"]["provider"], recurring="false",
                                  scheduled_time="now", execution_profile=entry["manifest"]["execution_profile"],
                                  access_policy=_canonical_json(policy["max_access"]),
                                  review_input_manifest=_canonical_json(entry["manifest"]),
                                  review_input_digest=entry["review_input_digest"],
                                  **{name: policy[name] for name in ("object", "scope", "effect")})
                    pairs = [[name, " " + json.dumps(value)] for name, value in values.items()]
                    body = template["instructions"]
                    for name, value in _approval_fields(conn, child_id, pairs, body, 1).items():
                        _set_pair(pairs, name, " " + value)
                    _write_task(conn, child_id, "queued", pairs, body, insert=True)
                    conn.execute("INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                                 "VALUES (?, ?, NULL, 'queued', 'derived-authorization')", (child_id, _now()))
                    conn.execute("INSERT INTO task_links (parent_id, child_id, subtask_key) VALUES (?, ?, ?)",
                                 (parent_id, child_id, key))
                    _record_authorization(conn, child_id, parent_id, key, snapshot["digest"], fields["review_input_digest"])
                    result.append(dict(key=key, id=child_id))
                row = conn.execute("SELECT frontmatter, body FROM tasks WHERE id = ?", (parent_id,)).fetchone()
                pairs = json.loads(row["frontmatter"])
                # The list, declaration, child rows, links and provenance commit together.
                _set_pair(pairs, "subtask_ids", " " + json.dumps(
                    ",".join(item["key"] + "=" + item["id"] for item in result)))
                _write_task(conn, parent_id, "active", pairs, row["body"], insert=False)
                conn.execute("INSERT OR REPLACE INTO subtask_plans (parent_id, plan) VALUES (?, ?)",
                             (parent_id, json.dumps(declarations)))
                _audit(conn, "subtasks_materialized", task_id=parent_id, children=result,
                       parent_digest=snapshot["digest"], manifest_digest=fields["review_input_digest"])
                return result
        except StaleToken:
            raise
        except (StateError, ValueError, KeyError, TypeError):
            raise StateError("subtask_authorization_required") from None

    def _materialize_writing_children(self, conn, parent_id, snapshot, declarations):
        fields = snapshot["fields"]
        policy = writing_subtask_policy(fields)
        parent = conn.execute("SELECT * FROM tasks WHERE id = ?", (parent_id,)).fetchone()
        parent_pairs = json.loads(parent["frontmatter"])
        if (_field(parent_pairs, "parent_task_id") or needs_run_authorization(parent_pairs)
                or conn.execute("SELECT 1 FROM task_links WHERE child_id = ?", (parent_id,)).fetchone()):
            raise StateError("subtask_authorization_required")
        templates = {t["key"]: t for t in policy["templates"]}
        selected = {}
        for declaration in declarations:
            if not isinstance(declaration, dict) or set(declaration) - {"title", "body", "provider"}:
                raise StateError("subtask_authorization_required")
            matches = [t for t in templates.values() if t["title"] == declaration.get("title")
                       and t["instructions"] == declaration.get("body")]
            if len(matches) != 1:
                raise StateError("subtask_authorization_required")
            writing_child_provider(fields.get("provider"), declaration.get("provider"), policy["providers"])
            template = matches[0]
            if template["key"] in selected:
                raise StateError("subtask_authorization_required")
            selected[template["key"]] = template
        existing = _active_authorizations(conn, parent_id)
        if len(set(existing) | set(selected)) > policy["max_children"]:
            raise StateError("subtask_authorization_required")
        # One immutable plan per execution: retries cannot replace/add/drop items.
        saved = conn.execute("SELECT plan FROM subtask_plans WHERE parent_id = ?", (parent_id,)).fetchone()
        if saved and json.loads(saved[0]) != declarations:
            raise StateError("subtask_authorization_required")
        manifest_digest = _manifest_digest(policy)
        result = []
        for key, template in selected.items():
            if key in existing:
                old = existing[key]
                child = conn.execute("SELECT * FROM tasks WHERE id = ?", (old["task_id"],)).fetchone()
                if (old["parent_digest"] != snapshot["digest"] or old["manifest_digest"] != manifest_digest
                        or approval_state(json.loads(child["frontmatter"]), child["body"])
                        or not _writing_child_matches(fields, child, key)):
                    raise StateError("subtask_authorization_required")
                result.append(dict(key=key, id=old["task_id"]))
                continue
            child_id = str(uuid.uuid4())
            provider = writing_child_provider(fields.get("provider"), None, policy["providers"])
            values = dict(title=template["title"], created=_now(),
                          parent_task_id=parent_id, subtask_key=key, priority=fields["priority"] or "normal",
                          recurring="false", scheduled_time="now",
                          access_policy=_canonical_json(policy["max_access"]),
                          **{k: policy[k] for k in ("object", "scope", "effect")})
            if provider:
                values["provider"] = provider
            pairs = [[name, " " + json.dumps(value)] for name, value in values.items()]
            body = template["instructions"]
            for name, value in _approval_fields(conn, child_id, pairs, body, 1).items():
                _set_pair(pairs, name, " " + value)
            # This exact child runs on the parent's execution consent, with its own
            # digest. It does not get a standing permission for future definitions.
            _set_pair(pairs, "approved_consent", ' "client"')
            _set_pair(pairs, "run_authorized_digest", " " + json.dumps(_field(pairs, "approved_digest")))
            _write_task(conn, child_id, "queued", pairs, body, insert=True)
            conn.execute("INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                         "VALUES (?, ?, NULL, 'queued', 'derived-authorization')", (child_id, _now()))
            conn.execute("INSERT INTO task_links (parent_id, child_id, subtask_key) VALUES (?, ?, ?)",
                         (parent_id, child_id, key))
            _record_authorization(conn, child_id, parent_id, key, snapshot["digest"], manifest_digest)
            result.append(dict(key=key, id=child_id))
        pairs = json.loads(parent["frontmatter"])
        _set_pair(pairs, "subtask_ids", " " + json.dumps(",".join(r["key"] + "=" + r["id"] for r in result)))
        _write_task(conn, parent_id, "active", pairs, parent["body"], insert=False)
        conn.execute("INSERT OR REPLACE INTO subtask_plans (parent_id, plan) VALUES (?, ?)",
                     (parent_id, json.dumps(declarations)))
        _audit(conn, "subtasks_materialized", task_id=parent_id, children=result,
               parent_digest=snapshot["digest"], manifest_digest=manifest_digest)
        return result

    def writing_child_snapshot(self, task_id: str, token: str) -> dict:
        """Revalidate derived write provenance at the executor/router launch boundary."""
        with _transaction(self.conn) as conn:
            snapshot = _execution_snapshot(conn, task_id, token)
            auth = conn.execute("SELECT * FROM task_authorizations WHERE task_id = ?", (task_id,)).fetchone()
            parent = conn.execute("SELECT * FROM tasks WHERE id = ?", (auth["parent_id"],)).fetchone() if auth else None
            child = conn.execute("SELECT frontmatter FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not parent or needs_run_authorization(json.loads(child["frontmatter"])):
                raise StateError("subtask_authorization_required")
            policy = writing_subtask_policy({k: _field(json.loads(parent["frontmatter"]), k) for k in MATERIAL_KEYS})
            snapshot["writing_providers"] = policy["providers"]
            return snapshot

    def legacy_children(self) -> list[dict]:
        """Subtasks created before derived authorizations existed: every task that names a
        parent (the frontmatter or a link) and has no authorization record. Read-only: nothing
        is backfilled from `parent_task_id`. `executable` is always false without derived provenance; a parent link is never backfilled into authority.
        `pending` marks the ones that are queued work blocked by that gap; the rest is history."""
        recorded = {r[0] for r in self.conn.execute("SELECT task_id FROM task_authorizations")}
        linked = {r[0]: r[1] for r in self.conn.execute("SELECT child_id, parent_id FROM task_links")}
        found = []
        for task in self.task_list():
            pairs = task["frontmatter"]
            parent = _field(pairs, "parent_task_id") or linked.get(task["id"])
            if not parent or task["id"] in recorded:
                continue
            approval = approval_state(pairs, task["body"]) or "valid"
            found.append(dict(id=task["id"], parent_id=parent, status=task["status"],
                              approval=approval,
                              # Work waiting for approval: only a queued task can be blocked by the
                              # missing authorization. Closed, failed, draft or planned history is not.
                              # An `active` child already passed its claim, where the authorization is
                              # checked (_provenance_problem); if it is requeued it counts again.
                              pending=task["status"] == "queued",
                              executable=False))
        return found

    # -- audit -------------------------------------------------------------

    def token_attempt_start(self, task_id: str, token: str, router_id: str,
                            provider: str, requested_model=None, *, task_input: bool = False) -> str:
        """Bind evidence to the live activation without touching its approved snapshot."""
        with _transaction(self.conn) as conn:
            if task_input:
                expected = self._task_input_measurement_provider(conn, task_id, token)
                if provider not in NATIVE_WRITING_PROVIDERS | {"ollama"} or (expected and expected != provider):
                    raise ReviewInputsInvalid("task_input_measurement_invalid")
            else:
                snap = _execution_snapshot(conn, task_id, token)
                if snap["fields"]["execution_profile"] not in VERIFIED_PROFILES:
                    raise ReviewInputsInvalid("review_input_mismatch")
                if snap["fields"]["provider"] != provider:
                    raise ReviewInputsInvalid("review_input_mismatch")
            execution_id = conn.execute(
                "SELECT execution_id FROM execution_reservations WHERE task_id = ?", (task_id,)).fetchone()[0]
            if conn.execute("SELECT 1 FROM token_attempts WHERE execution_id = ? AND finished_at IS NULL",
                            (execution_id,)).fetchone():
                raise StateError("token_attempt_already_active")
            attempt_id = uuid.uuid4().hex
            conn.execute("INSERT INTO token_attempts "
                         "(id, task_id, execution_id, router_id, provider, requested_model, started_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (attempt_id, task_id, execution_id, router_id, provider, requested_model, _now()))
        return attempt_id

    def _token_attempt_owner(self, conn, attempt_id, token):
        row = conn.execute("SELECT * FROM token_attempts WHERE id = ?", (attempt_id,)).fetchone()
        if row is None:
            raise StateError("token_attempt_unknown")
        res = conn.execute("SELECT token, execution_id FROM execution_reservations WHERE task_id = ?",
                           (row["task_id"],)).fetchone()
        if not res or not token or res["token"] != token or res["execution_id"] != row["execution_id"]:
            raise StaleToken("token attempt owner is not current")
        if row["finished_at"]:
            raise StateError("token_attempt_finished")
        return row

    def token_attempt_launch(self, attempt_id, token, *, binary, cli_version):
        with _transaction(self.conn) as conn:
            self._token_attempt_owner(conn, attempt_id, token)
            conn.execute("UPDATE token_attempts SET status = 'running', binary = ?, cli_version = ? WHERE id = ?",
                         (str(binary)[:1000], str(cli_version)[:160] if cli_version else None, attempt_id))

    def token_observe(self, attempt_id, token, position, observation):
        """A committed selection of original measurement fields; replay is idempotent."""
        import token_usage
        payload = token_usage.clean_observation(observation)
        if not isinstance(position, int) or isinstance(position, bool) or position < 1:
            raise FormatError("token_position_invalid")
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(raw.encode()) > 65536:
            raise FormatError("token_observation_too_large")
        digest = hashlib.sha256(raw.encode()).hexdigest()
        with _transaction(self.conn) as conn:
            self._token_attempt_owner(conn, attempt_id, token)
            prior = conn.execute("SELECT sha256 FROM token_observations WHERE attempt_id = ? AND position = ?",
                                 (attempt_id, position)).fetchone()
            if prior and prior[0] != digest:
                raise FormatError("token_observation_conflict")
            conn.execute("INSERT OR IGNORE INTO token_observations VALUES (?, ?, ?, ?, ?)",
                         (attempt_id, position, _now(), raw, digest))

    def token_attempt_finish(self, attempt_id, token, status, capture_error=None, *, task_input=False):
        if status not in {"success", "failed", "timeout", "not_launched"}:
            raise FormatError("token_status_invalid")
        refusal = None
        with _transaction(self.conn) as conn:
            attempt = self._token_attempt_owner(conn, attempt_id, token)
            if task_input and status == "success":
                try:
                    self._task_input_measurement_provider(conn, attempt["task_id"], token)
                except (ReviewInputsInvalid, ContinuationInvariantBroken) as exc:
                    refusal = exc
                    status = "failed"
            conn.execute("UPDATE token_attempts SET status = ?, finished_at = ?, capture_error = ? WHERE id = ?",
                         (status, _now(), capture_error, attempt_id))
        if refusal is not None:
            raise refusal

    def task_token_usage(self, task_id):
        """Read-only projection used by both Console and MCP, never a second ledger."""
        import token_usage
        attempts = []
        for row in self.conn.execute("SELECT * FROM token_attempts WHERE task_id = ? ORDER BY started_at, id", (task_id,)):
            public_fields = ("id", "task_id", "execution_id", "router_id", "provider", "requested_model",
                             "started_at", "finished_at", "status", "capture_error", "cli_version")
            item = {key: row[key] for key in public_fields}
            item["launch_confirmed"] = row["binary"] is not None
            item["observations"] = [dict(position=r["position"], captured_at=r["captured_at"],
                                         sha256=r["sha256"], original=json.loads(r["payload"]))
                                    for r in self.conn.execute("SELECT * FROM token_observations "
                                    "WHERE attempt_id = ? ORDER BY position", (row["id"],))]
            attempts.append(item)
        return token_usage.project(attempts)

    def audit_append(self, row: dict) -> int:
        line = json.dumps(row, ensure_ascii=True)
        with _transaction(self.conn) as conn:
            cur = conn.execute("INSERT INTO audit (ts, event, router_id, row) VALUES (?, ?, ?, ?)",
                               (row.get("ts"), row.get("event"), row.get("router_id"), line))
        return int(cur.lastrowid)

    def audit_import_line(self, line: str) -> int:
        """Store one audit line as written (spacing, key order, escapes)."""
        text = line.rstrip("\n")
        row = json.loads(text)
        with _transaction(self.conn) as conn:
            cur = conn.execute("INSERT INTO audit (ts, event, router_id, row) VALUES (?, ?, ?, ?)",
                               (row.get("ts"), row.get("event"), row.get("router_id"), text))
        return int(cur.lastrowid)

    def audit_file_register(self) -> None:
        """The audit file existed on disk, whether or not it had lines."""
        with _transaction(self.conn) as conn:
            conn.execute("INSERT OR IGNORE INTO audit_source (id) VALUES (1)")

    def audit_file_present(self) -> bool:
        return self.conn.execute("SELECT 1 FROM audit_source WHERE id = 1").fetchone() is not None

    def audit_lines(self) -> list[str]:
        """Every audit line, verbatim, in order: what an export writes back."""
        return [r[0] for r in self.conn.execute("SELECT row FROM audit ORDER BY seq")]

    def audit_rows(self, event: Optional[str] = None, limit: Optional[int] = None) -> list[dict]:
        sql, args = "SELECT row FROM audit", []
        if event:
            sql += " WHERE event = ?"
            args.append(event)
        sql += " ORDER BY seq DESC"
        if limit:
            sql += " LIMIT ?"
            args.append(limit)
        return [json.loads(r[0]) for r in reversed(self.conn.execute(sql, args).fetchall())]

    # -- continuity --------------------------------------------------------

    def continuity_get(self) -> Optional[dict]:
        row = self.conn.execute("SELECT data FROM continuity WHERE id = 1").fetchone()
        return json.loads(row[0]) if row else None

    def agent_continuity(self, planet: str, agent: str, responsibility: str,
                         task_id: str) -> dict:
        """Read one recorded task checkpoint, never choose a task implicitly."""
        task = self.task_get(task_id)
        if task is None:
            raise ValueError("continuity task not found")
        fields = {key: value_of(value) for key, value in task["frontmatter"]}
        for key, expected in (("planet", planet), ("agent", agent),
                              ("responsibility", responsibility)):
            if fields.get(key) != expected:
                raise ValueError(f"continuity {key} does not match requested identity")
        owner = _read_owner_file(self.root)
        if owner is None:
            raise ValueError("runtime owner missing")
        if fields.get("workspace_id") != owner["workspace_id"]:
            raise ValueError("continuity workspace does not match runtime owner")
        raw = fields.get("continuity_checkpoint")
        try:
            checkpoint = json.loads(raw)
        except (TypeError, ValueError):
            raise ValueError("continuity checkpoint must be a JSON object") from None
        if not isinstance(checkpoint, dict):
            raise ValueError("continuity checkpoint must be a JSON object")
        return {"workspace_id": fields["workspace_id"], "planet": planet,
                "agent": agent, "responsibility": responsibility,
                "task_id": task_id, "agent_contract": fields.get("agent_contract"),
                "continuity_checkpoint": checkpoint}

    def continuity_text(self) -> Optional[str]:
        row = self.conn.execute("SELECT data FROM continuity WHERE id = 1").fetchone()
        return row[0] if row else None

    def continuity_import_text(self, text: str) -> None:
        """Store the continuity document exactly as written."""
        json.loads(text)
        with _transaction(self.conn) as conn:
            conn.execute("INSERT INTO continuity (id, data, updated_at) VALUES (1, ?, ?) "
                         "ON CONFLICT(id) DO UPDATE SET data = excluded.data, "
                         "updated_at = excluded.updated_at", (text, _now()))

    def continuity_update(self, change) -> dict:
        """Read-modify-write in one transaction: `change(current_or_None) -> new`."""
        with _transaction(self.conn) as conn:
            row = conn.execute("SELECT data FROM continuity WHERE id = 1").fetchone()
            data = change(json.loads(row[0]) if row else None)
            text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            conn.execute("INSERT INTO continuity (id, data, updated_at) VALUES (1, ?, ?) "
                         "ON CONFLICT(id) DO UPDATE SET data = excluded.data, "
                         "updated_at = excluded.updated_at", (text, _now()))
        return data

    def continuity_adopt_legacy(self, workspace: Path) -> str:
        """Copy a pre-v0.25.7 record from sun/runtime into this row, once.

        The newer side wins. The legacy file is renamed to a unique backup.
        Returns "none", "adopted" or "kept". OSError means try again next time.
        """
        legacy = Path(workspace) / "sun" / "runtime" / "continuity" / "active.json"
        if not legacy.is_file():
            return "none"
        if not os.access(legacy.parent, os.W_OK):
            raise OSError(f"cannot adopt continuity from {legacy}")
        try:
            text = legacy.read_text(encoding="utf-8")
            data = json.loads(text)
            # The winner may rename the file between the read and this stat.
            # The file disappearing is the expected race, not a disk error.
            mtime = legacy.stat().st_mtime
        except FileNotFoundError:
            return "none"
        except json.JSONDecodeError as exc:
            raise OSError(f"continuity legacy is not json: {exc}") from exc
        if not isinstance(data, dict):
            raise OSError("continuity legacy is not an object")
        row = self.conn.execute("SELECT updated_at FROM continuity WHERE id = 1").fetchone()
        adopt = row is None or mtime > _epoch(row[0] or "")
        if adopt:
            self.continuity_import_text(text if text.endswith("\n") else text + "\n")
        backup = _unique_sibling(legacy, "migrated")
        try:
            legacy.rename(backup)
        except FileNotFoundError:
            return "none"
        return "adopted" if adopt else "kept"

    # -- mandate events ----------------------------------------------------

    def delegation_event_append(self, mandate: str, stream: str, row: dict) -> int:
        line = json.dumps(row, ensure_ascii=False)
        with _transaction(self.conn) as conn:
            _register_stream(conn, mandate, stream)
            cur = conn.execute("INSERT INTO delegation_events (mandate, stream, ts, row) "
                               "VALUES (?, ?, ?, ?)", (mandate, stream, row.get("ts"), line))
        return int(cur.lastrowid)

    def delegation_stream_register(self, mandate: str, stream: str) -> None:
        """Record that a stream exists, with or without events."""
        with _transaction(self.conn) as conn:
            _register_stream(conn, mandate, stream)

    def delegation_streams(self) -> list[tuple[str, str]]:
        return [(r[0], r[1]) for r in self.conn.execute(
            "SELECT mandate, stream FROM delegation_streams ORDER BY mandate, stream")]

    def delegation_event_import_line(self, mandate: str, stream: str, line: str) -> int:
        """Store one mandate event line as written."""
        text = line.rstrip("\n")
        row = json.loads(text)
        with _transaction(self.conn) as conn:
            _register_stream(conn, mandate, stream)
            cur = conn.execute("INSERT INTO delegation_events (mandate, stream, ts, row) "
                               "VALUES (?, ?, ?, ?)", (mandate, stream, row.get("ts"), text))
        return int(cur.lastrowid)

    def delegation_event_lines(self, mandate: str, stream: str = "events") -> list[str]:
        return [r[0] for r in self.conn.execute(
            "SELECT row FROM delegation_events WHERE mandate = ? AND stream = ? ORDER BY seq",
            (mandate, stream))]

    def delegation_events(self, mandate: str, stream: str = "events") -> list[dict]:
        return self._delegation_events(self.conn, mandate, stream)

    @staticmethod
    def _delegation_events(conn, mandate: str, stream: str) -> list[dict]:
        events = [json.loads(r[0]) for r in conn.execute(
            "SELECT row FROM delegation_events WHERE mandate = ? AND stream = ? ORDER BY seq",
            (mandate, stream))]
        if not all(isinstance(e, dict) for e in events):
            raise ValueError(f"damaged event of {mandate}: not an object")
        return events

    def delegation_decide_append(self, mandate: str, stream: str, decide, apply=None):
        """One transaction: `decide(events)` returns a row to append, or a list of errors.
        `apply()` runs once the row is in and before the commit: if it raises, no row stays."""
        with _transaction(self.conn) as conn:
            outcome = decide(self._delegation_events(conn, mandate, stream))
            if isinstance(outcome, list):
                return outcome
            line = json.dumps(outcome, ensure_ascii=False)
            _register_stream(conn, mandate, stream)
            conn.execute("INSERT INTO delegation_events (mandate, stream, ts, row) "
                         "VALUES (?, ?, ?, ?)",
                         (mandate, stream, outcome.get("ts"), line))
            if apply is not None:
                apply()
            return outcome

    # -- overview ----------------------------------------------------------

    def counts(self) -> dict:
        return dict(
            tasks={r[0]: r[1] for r in self.conn.execute(
                "SELECT status, COUNT(*) FROM tasks GROUP BY status ORDER BY status")},
            audit=self.conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0],
            delegation_events=self.conn.execute("SELECT COUNT(*) FROM delegation_events").fetchone()[0],
            continuity=bool(self.conn.execute("SELECT 1 FROM continuity").fetchone()),
        )

    def console_task_counts(self) -> dict:
        """Counts the console shows, from the console_task_counts view."""
        rows = self.conn.execute(
            "SELECT state, n, recurring FROM console_task_counts").fetchall()
        return {state: {"n": n, "recurring": recurring} for state, n, recurring in rows}


def _open_ready(base: Path, auto_backup: bool) -> Session:
    """Open a sqlite session. The caller already holds the state lock."""
    path = db_path(base)
    if not path.is_file():
        raise StateUnavailable(f"{path} is missing although the format says sqlite")
    conn = _connect(path)
    try:
        version = _schema_version(conn)
        if version != SCHEMA_VERSION:
            raise StateUnavailable(
                f"state schema v{version}, this code speaks v{SCHEMA_VERSION}: "
                "the schema migration has not run")
        if auto_backup:
            _daily_backup(conn, base)
        return Session(conn, base)
    except Exception:
        conn.close()
        raise


@contextmanager
def read_session(root=None, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[Session]:
    """A read that creates nothing.

    Opens the existing state.lock shared and holds it until the caller is done.
    Refuses when the lock, the owner, the format, or the schema is missing.
    Does not take the daily backup.
    """
    base = _root(root)
    with _flock_existing(base, timeout):
        _require_owner(base)
        fmt = read_format(base)
        if fmt != FORMAT_SQLITE:
            raise StateUnavailable(
                f"runtime state format is {fmt or 'unset'}, not sqlite: "
                "this runtime has not been migrated to solar-state")
        store = _open_readonly(base)
        try:
            yield store
        finally:
            store.conn.close()


@contextmanager
def session(root=None, timeout: float = DEFAULT_LOCK_TIMEOUT,
            auto_backup: bool = True) -> Iterator[Session]:
    """The door for every read and write. Holds the shared lock throughout."""
    base = _root(root)
    with _flock(base, exclusive=False, timeout=timeout):
        _require_owner(base)
        fmt = read_format(base)
        if fmt != FORMAT_SQLITE:
            raise StateUnavailable(
                f"runtime state format is {fmt or 'unset'}, not sqlite: "
                "this runtime has not been migrated to solar-state")
        store = _open_ready(base, auto_backup)
        try:
            yield store
        finally:
            store.conn.close()


@contextmanager
def operate(root=None, timeout: float = DEFAULT_LOCK_TIMEOUT,
            auto_backup: bool = True) -> Iterator[tuple]:
    """Shared lock for a caller that still has a file queue and a sqlite queue.

    The format is read inside the lock, and the lock is held until the caller
    finishes the file write or the sqlite write. `unset` and `files` yield
    `(format, None)`. `sqlite` yields `(sqlite, Session)`. Any other marker
    refuses: it is not treated as the file queue. A cutover cannot take the
    exclusive lock until this returns.
    """
    base = _root(root)
    with _flock(base, exclusive=False, timeout=timeout):
        _require_owner(base)
        fmt = read_format(base)
        if fmt not in (None, FORMAT_FILES, FORMAT_SQLITE):
            raise StateUnavailable(
                f"runtime state format is {fmt!r}: expected unset, files or sqlite")
        if fmt != FORMAT_SQLITE:
            yield fmt, None
            return
        store = _open_ready(base, auto_backup)
        try:
            yield FORMAT_SQLITE, store
        finally:
            store.conn.close()


def describe(root=None, timeout: float = DEFAULT_LOCK_TIMEOUT) -> dict:
    """Format, schema and counts, all read under one shared lock, so a cutover is
    never seen half done. When a session would refuse, says why instead."""
    base = _root(root)
    with _flock(base, exclusive=False, timeout=timeout):
        info: dict[str, Any] = dict(root=str(base), format=read_format(base),
                                    db=str(db_path(base)), expected_schema=SCHEMA_VERSION,
                                    schema=None, ready=False, reason=None)
        path = db_path(base)
        if path.is_file():
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                info["schema"] = _schema_version(conn)
                if info["format"] == FORMAT_SQLITE and info["schema"] == SCHEMA_VERSION:
                    info["counts"] = Session(conn, base).counts()
                    info["ready"] = True
            finally:
                conn.close()
        if info["ready"]:
            try:
                _require_owner(base)
            except StateUnavailable as exc:
                info["ready"] = False
                info["reason"] = str(exc)
        elif info["format"] != FORMAT_SQLITE:
            info["reason"] = f"format is {info['format'] or 'unset'}, not sqlite"
        elif info["schema"] is None:
            info["reason"] = "the base is missing"
        else:
            info["reason"] = f"schema v{info['schema']}, this code speaks v{SCHEMA_VERSION}"
        return info


# ---------------------------------------------------------------------------
# Cutover: the only place the schema and the format change
# ---------------------------------------------------------------------------

class Cutover:
    """Held under the exclusive lock. `solar state migrate` and `rollback` use it."""

    def __init__(self, root: Path):
        self.root = root

    def upgrade_schema(self) -> dict:
        """Create or upgrade the base. An existing base is copied first."""
        path = db_path(self.root)
        existed = path.is_file()
        conn = _connect(path)
        try:
            current = _schema_version(conn)
            if current > SCHEMA_VERSION:
                raise StateUnavailable(
                    f"state schema v{current} is newer than this code (v{SCHEMA_VERSION})")
            backup = None
            if existed and current < SCHEMA_VERSION:
                backup = _backup_to(conn, backup_dir(self.root, "pre-migration"),
                                    f"state-v{current}-to-v{SCHEMA_VERSION}-{_stamp()}.sqlite")
            try:
                # All versions in one transaction (user_version is part of it): a migration
                # that fails leaves the base exactly as it was. The same loop builds a new
                # base, so a migration that cannot run inside a transaction (VACUUM, a
                # PRAGMA that commits) breaks that too; a test pins it.
                with _transaction(conn):
                    for version in range(current + 1, SCHEMA_VERSION + 1):
                        # Statement by statement: executescript() would COMMIT mid-transaction.
                        for statement in _statements(MIGRATIONS[version - 1]):
                            conn.execute(statement)
                        if version == 7:
                            for hold in _legacy_cleanup_holds(self.root):
                                conn.execute("INSERT OR REPLACE INTO execution_cleanup_holds VALUES (?, ?)",
                                             (str(hold.get("task_id") or "?"), json.dumps(hold, sort_keys=True)))
                        if version == 1:
                            conn.executemany("INSERT INTO statuses (name) VALUES (?)",
                                             [(s,) for s in STATUSES])
                            conn.executemany("INSERT INTO transitions VALUES (?, ?)", TRANSITIONS)
                        conn.execute(f"PRAGMA user_version = {version}")
            except BaseException:
                if backup is not None:
                    Path(backup).unlink(missing_ok=True)    # a copy of a base nothing changed
                raise
            if current < 7:
                legacy = self.root / CLEANUP_HOLDS_NAME
                if legacy.exists():
                    try:
                        legacy.replace(legacy.with_suffix(".json.migrated-v7"))
                    except OSError:
                        _LOG.warning("legacy holds imported; could not archive %s", legacy)
            return dict(from_version=current, to_version=SCHEMA_VERSION,
                        backup=str(backup) if backup else None)
        finally:
            conn.close()

    def set_format(self, value: str) -> None:
        if value not in (FORMAT_SQLITE, FORMAT_FILES):
            raise ValueError(value)
        path = format_path(self.root)
        tmp = path.with_name(f".{path.name}.{os.getpid()}")
        tmp.write_text(value + "\n", encoding="utf-8")
        os.replace(tmp, path)

    def session(self) -> Session:
        """A session inside the cutover: no shared lock, no format check."""
        conn = _connect(db_path(self.root))
        return Session(conn, self.root)


def _statements(script: str) -> list[str]:
    cleaned = "\n".join(line.split("--", 1)[0] for line in script.splitlines())
    return [s.strip() for s in cleaned.split(";") if s.strip()]


@contextmanager
def cutover(root=None, timeout: float = DEFAULT_LOCK_TIMEOUT) -> Iterator[Cutover]:
    base = _root(root)
    with _flock(base, exclusive=True, timeout=timeout):
        _require_owner(base)
        yield Cutover(base)


# ---------------------------------------------------------------------------
# CLI (for Bash): JSON out, exit 2 on a refusal
# ---------------------------------------------------------------------------

def _print(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def _cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="solar_state.py", description=__doc__.split("\n")[0])
    parser.add_argument("--root", default=None, help="runtime root (default: solar-paths)")
    sub = parser.add_subparsers(dest="area", required=True)

    status = sub.add_parser("status", help="format, schema and counts, under the shared lock")
    status.add_argument("--timeout", type=float, default=DEFAULT_LOCK_TIMEOUT)
    owner = sub.add_parser("owner").add_subparsers(dest="cmd", required=True)
    owner_claim = owner.add_parser("claim")
    owner_claim.add_argument("--workspace", required=True)
    owner_claim.add_argument("--id", default=None)
    owner_claim.add_argument("--rebind", action="store_true")
    owner.add_parser("show")
    owner_replace = owner.add_parser("replace-id")
    owner_replace.add_argument("--id", required=True)
    backup = sub.add_parser("backup", help="take a copy now")
    backup.add_argument("--kind", default="daily", choices=("daily", "manual"))

    task = sub.add_parser("task").add_subparsers(dest="cmd", required=True)
    create = task.add_parser("create")
    create.add_argument("--status", default="draft", choices=CREATE_STATUSES)
    create.add_argument("--field", action="append", default=[], metavar="KEY=VALUE")
    create.add_argument("--body", default=None)
    create.add_argument("--body-file", default=None)
    for name in ("get", "show"):
        task.add_parser(name).add_argument("id")
    lister = task.add_parser("list")
    lister.add_argument("--status", default=None)
    setter = task.add_parser("set")
    setter.add_argument("id")
    setter.add_argument("key")
    setter.add_argument("value")
    notice = task.add_parser("notice", help="record how the notice of one run ended; refused for an older run")
    notice.add_argument("id")
    notice.add_argument("--run", required=True)
    notice.add_argument("--error", default=None, help="a failure code; omit to record delivery")
    notice.add_argument("--at", default=None)
    move = task.add_parser("transition")
    move.add_argument("id")
    move.add_argument("to", choices=STATUSES)
    move.add_argument("--from", dest="expected_from", default=None)
    move.add_argument("--actor", default=None)
    move.add_argument("--token", default=os.environ.get("SOLAR_TASK_TOKEN") or None,
                      help="execution token, needed to move an active task out of active")
    claim = task.add_parser("claim")
    claim.add_argument("id")
    claim.add_argument("--worker", required=True)
    claim.add_argument("--stamp-last-run", action="store_true",
                       help="record recurring_last_run in the claim transaction")
    occurrence = task.add_parser(
        "stamp-occurrence",
        help="record recurring_last_run unless this claim resumes an open subtask batch")
    occurrence.add_argument("id")
    task.add_parser("list-unapproved", help="queued tasks the worker will not claim, and why")
    draft = task.add_parser("return-to-draft", help="queued -> draft, approval withdrawn")
    draft.add_argument("id")
    draft.add_argument("--expected-row-version", type=int, required=True)
    nxt = task.add_parser("claim-next")
    nxt.add_argument("--worker", required=True)
    nxt.add_argument("--exclude", default="", help="comma-separated ids to skip")
    token_default = os.environ.get("SOLAR_TASK_TOKEN") or None
    release = task.add_parser("release")
    release.add_argument("id")
    release.add_argument("--worker", required=True)
    release.add_argument("--token", default=token_default)
    done = task.add_parser("complete")
    done.add_argument("id")
    done.add_argument("--cancelled", action="store_true")
    done.add_argument("--token", default=token_default)
    fail = task.add_parser("fail")
    fail.add_argument("id")
    fail.add_argument("--suffix", default="")
    fail.add_argument("--field", action="append", default=[], metavar="KEY=VALUE")
    fail.add_argument("--token", default=token_default)
    waiting = task.add_parser("await")
    waiting.add_argument("id")
    waiting.add_argument("--child", action="append", default=[])
    waiting.add_argument("--token", default=token_default)
    task.add_parser("reservations", help="what is running and what each holds")
    task.add_parser("legacy-children", help="subtasks without a derived authorization record")
    adopt = task.add_parser("adopt", help="take over an active task nobody runs, with a new token")
    adopt.add_argument("id")
    adopt.add_argument("--worker", required=True)
    for name in ("attach", "heartbeat"):
        sub_cmd = task.add_parser(name)
        sub_cmd.add_argument("id")
        sub_cmd.add_argument("--token", default=token_default, required=token_default is None)
        if name == "attach":
            sub_cmd.add_argument("--pid", type=int, default=None)
    task.add_parser("status").add_argument("id")
    field = task.add_parser("field")
    field.add_argument("id")
    field.add_argument("key")
    task.add_parser("snapshot").add_argument("id")
    task.add_parser("short-id").add_argument("id")
    task.add_parser("wait").add_argument("id")
    unset = task.add_parser("unset")
    unset.add_argument("id")
    unset.add_argument("key")
    task.add_parser("write-body", help="replace the body with stdin").add_argument("id")
    origin = task.add_parser("find-origin")
    origin.add_argument("origin_request_id")
    link = task.add_parser("link")
    link.add_argument("parent")
    link.add_argument("child")
    link.add_argument("--key", default=None)
    task.add_parser("counts")
    for name in ("approve", "cancel", "requeue"):
        task.add_parser(name).add_argument("id")

    audit = sub.add_parser("audit").add_subparsers(dest="cmd", required=True)
    audit.add_parser("append", help="one JSON row on stdin")
    rows = audit.add_parser("rows")
    rows.add_argument("--event", default=None)
    rows.add_argument("--limit", type=int, default=None)

    policy = sub.add_parser("async-policy").add_subparsers(dest="cmd", required=True)
    policy.add_parser("status", help="applied revision, proposal file and differences")
    policy_apply = policy.add_parser("apply", help="apply the proposal file as a new revision")
    policy_apply.add_argument("--digest", default=None, help="digest the approval was bound to")
    sub.add_parser("maintenance", help="the update barrier, if one is held")

    cont = sub.add_parser("continuity").add_subparsers(dest="cmd", required=True)
    cont.add_parser("get")
    cont.add_parser("put", help="the whole JSON document on stdin")

    args = parser.parse_args(argv)
    root = _root(args.root)
    try:
        if args.area == "status":
            _print(describe(root, timeout=args.timeout))
            return 0
        if args.area == "owner":
            if args.cmd == "claim":
                _print(claim_owner(args.workspace, args.id, rebind=args.rebind, root=root))
            elif args.cmd == "show":
                _print(owner_record(root))
            elif args.cmd == "replace-id":
                _print(replace_owner_id(args.id, root=root))
            return 0
        if args.area == "maintenance":
            _print(dict(held=maintenance_state(root) is not None, state=maintenance_state(root)))
            return 0
        if args.area == "task" and args.cmd in ("short-id", "wait"):
            with read_session(root) as s:                # a question about a notice never creates a backup
                if args.cmd == "short-id":
                    _print(dict(id=args.id, short_id=s.task_short_id(args.id)))
                else:
                    _print(dict(id=args.id, wait=s.approval_wait(args.id), limit_off=approval_wait_limit() is None))
            return 0
        with session(root) as s:
            if args.area == "backup":
                _print(dict(path=str(backup_now(s.conn, root, args.kind))))
            elif args.area == "task":
                if args.cmd == "create":
                    fields = []
                    for item in args.field:
                        key, sep, value = item.partition("=")
                        if not sep:
                            parser.error(f"--field expects KEY=VALUE, got {item!r}")
                        fields.append((key, value))
                    body = (Path(args.body_file).read_text(encoding="utf-8")
                            if args.body_file else (args.body or ""))
                    _print(dict(id=s.task_create(fields, body, status=args.status)))
                elif args.cmd == "get":
                    task = s.task_get(args.id)
                    if task is None:
                        raise StateError(f"no task {args.id}")
                    _print(task)
                elif args.cmd == "show":
                    sys.stdout.write(s.task_export(args.id))
                elif args.cmd == "list":
                    _print([{
                        "id": t["id"], "status": t["status"], "title": t["title"],
                        "priority": t["priority"], "created": t["created"],
                        "scheduled_time": t["scheduled_time"], "recurring": bool(t["recurring"]),
                        "fields": {key: value_of(rest) for key, rest in t["frontmatter"]},
                    } for t in s.task_list(args.status)])
                elif args.cmd == "set":
                    s.task_set(args.id, args.key, args.value)
                    _print(dict(id=args.id, key=args.key))
                elif args.cmd == "notice":
                    recorded = s.task_notice_record(args.id, args.run, error=args.error, at=args.at)
                    _print(dict(id=args.id, recorded=recorded))
                elif args.cmd == "transition":
                    came = s.task_transition(args.id, args.to, args.expected_from, actor=args.actor,
                                             token=args.token)
                    _print(dict(id=args.id, from_status=came, to_status=args.to))
                elif args.cmd == "stamp-occurrence":
                    stamped = s.stamp_recurring_occurrence(args.id)
                    _print(dict(id=args.id, stamped=stamped))
                elif args.cmd == "claim":
                    result = s.task_claim_detail(args.id, args.worker,
                                               stamp_last_run=args.stamp_last_run)
                    _print(dict(id=args.id, **{k: v for k, v in result.items()
                                               if v is not None}))
                    return 0 if result["claimed"] else 3
                elif args.cmd == "list-unapproved":
                    _print(s.tasks_unapproved())
                elif args.cmd == "return-to-draft":
                    _print(s.task_return_to_draft(args.id, expected_row_version=args.expected_row_version,
                                                  actor="cli"))
                elif args.cmd == "claim-next":
                    excluded = [part for part in args.exclude.split(",") if part]
                    result = s.task_claim_next_detail(args.worker, exclude=excluded)
                    task = result["task"]
                    _print(dict(id=task["id"] if task else None,
                                title=task["title"] if task else None,
                                claimed=task is not None, token=result["token"],
                                waiting=result["waiting"]))
                elif args.cmd == "release":
                    s.task_release(args.id, args.worker, token=args.token)
                    _print(dict(id=args.id, status="queued"))
                elif args.cmd == "complete":
                    landed = s.task_complete(args.id, cancelled=args.cancelled, token=args.token)
                    _print(dict(id=args.id, status=landed))
                elif args.cmd == "fail":
                    fields = []
                    for item in args.field:
                        key, sep, value = item.partition("=")
                        if not sep:
                            parser.error(f"--field expects KEY=VALUE, got {item!r}")
                        fields.append((key, value))
                    run = s.task_fail(args.id, args.suffix, fields=dict(fields), token=args.token)
                    _print(dict(id=args.id, status="error", run=run))
                elif args.cmd == "await":
                    s.task_await(args.id, args.child, token=args.token)
                    _print(dict(id=args.id, status="queued"))
                elif args.cmd == "reservations":
                    _print(s.reservations())
                elif args.cmd == "legacy-children":
                    _print(s.legacy_children())
                elif args.cmd == "adopt":
                    result = s.task_adopt(args.id, args.worker)
                    _print(dict(id=args.id, **result))
                    return 0 if result["adopted"] or result.get("released") else 3
                elif args.cmd == "attach":
                    s.reservation_attach(args.id, args.token, pid=args.pid)
                    _print(dict(id=args.id))
                elif args.cmd == "heartbeat":
                    s.reservation_heartbeat(args.id, args.token)
                    _print(dict(id=args.id))
                elif args.cmd == "status":
                    status = s.task_status(args.id)
                    if status is None:
                        raise StateError(f"no task {args.id}")
                    _print(dict(id=args.id, status=status))
                elif args.cmd == "field":
                    _print(dict(id=args.id, key=args.key, value=s.task_field(args.id, args.key)))
                elif args.cmd == "snapshot":
                    _print(s.task_snapshot(args.id))
                elif args.cmd == "unset":
                    s.task_unset(args.id, args.key)
                    _print(dict(id=args.id, key=args.key))
                elif args.cmd == "write-body":
                    s.task_set_body(args.id, sys.stdin.read())
                    _print(dict(id=args.id))
                elif args.cmd == "find-origin":
                    _print(dict(id=s.task_find_origin(args.origin_request_id)))
                elif args.cmd == "link":
                    s.task_link(args.parent, args.child, args.key)
                    _print(dict(parent=args.parent, child=args.child))
                elif args.cmd == "counts":
                    _print(s.counts()["tasks"])
                elif args.cmd == "approve":
                    came = s.task_approve(args.id)
                    _print(dict(id=args.id, from_status=came, to_status="queued"))
                elif args.cmd == "requeue":
                    came = s.task_requeue(args.id)
                    _print(dict(id=args.id, from_status=came, to_status="queued"))
                elif args.cmd == "cancel":
                    _print(s.task_cancel(args.id))
            elif args.area == "audit":
                if args.cmd == "append":
                    _print(dict(seq=s.audit_append(json.loads(sys.stdin.read()))))
                else:
                    _print(s.audit_rows(args.event, args.limit))
            elif args.area == "async-policy":
                if args.cmd == "status":
                    _print(s.async_policy_status())
                else:
                    proposal = read_proposal(root)
                    _print(s.async_policy_apply(proposal["document"], actor="cli",
                                                expected_digest=args.digest))
            elif args.area == "continuity":
                if args.cmd == "get":
                    _print(s.continuity_get())
                else:
                    document = json.loads(sys.stdin.read())
                    _print(s.continuity_update(lambda _current: document))
        return 0
    except TaskAuthorizationRefused as exc:
        print(json.dumps(dict(error=type(exc).__name__, detail=str(exc),
                              code=exc.code, readiness=exc.readiness)), file=sys.stderr)
        return 2
    except StateError as exc:
        print(json.dumps(dict(error=type(exc).__name__, detail=str(exc))), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_cli(sys.argv[1:]))
