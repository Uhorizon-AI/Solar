"""Cutover between the file runtime and solar-state: migrate, rollback, rehearse."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import solar_state as st
import solar_state_cutover as cut


@pytest.fixture(autouse=True)
def _quiet_process_table(tmp_path_factory, monkeypatch):
    """The CLI and the default lister read the machine's process table. Another checkout's
    supervisor, or a parallel test run, must not make these tests wait: they read an empty one."""
    table = tmp_path_factory.mktemp("ps") / "table.txt"
    table.write_text("", encoding="utf-8")
    monkeypatch.setenv("SOLAR_CUTOVER_PS_OUTPUT_FILE", str(table))

_SCRIPT = Path(cut.__file__)

AUDIT = ['{"ts": "t1",  "event":"start", "router_id":"r1", "nota":"ñ"}',
         '{"router_id": "r1", "event": "end", "ts": "t2"}']
CONTINUITY = '{\n  "active_task": "x",\n  "channels_seen": ["telegram"]\n}\n'


def _task(tid: str, status: str, extra: str = "", title: str = "t") -> str:
    return f'---\nid: "{tid}"\ntitle: "{title}"\nstatus: {status}\npriority: normal\n{extra}---\n\n# {title}\n'


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    """A file runtime shaped like the real one."""
    root = tmp_path / "runtime"
    tasks = root / "async-tasks"
    _write(tasks / "completed" / "parent-task.md",
           _task("p1", "completed", 'subtask_ids: "a=c1,b=c2"\n', "Parent"))
    _write(tasks / "completed" / "child-one.md", _task("c1", "completed", 'parent_task_id: "p1"\n'))
    _write(tasks / "completed" / "child-two.md", _task("c2", "completed", 'parent_task_id: "p1"\n'))
    _write(tasks / "drafts" / "a-draft.md", _task("d1", "draft"))
    _write(tasks / "queued" / "queued-one.md", _task("q1", "queued", 'origin_channel: telegram\n'))
    _write(tasks / "archive" / "old-recurring.md", _task("r1", "queued", "recurring: true\n"))  # folder wins
    _write(tasks / "error" / "broken.md", _task("e1", "error"))
    _write(tasks / "logs" / "parent-task.log", "log of the parent\n")
    _write(tasks / "logs" / "orphan.log", "a log without a task\n")
    _write(tasks / "subtasks" / "p1.json", '[\n  {"title": "A", "provider": "codex"}\n]')
    _write(tasks / "cancellation" / "q1.json", json.dumps({"task_id": "q1", "status": "cancellation_requested"}))
    _write(tasks / "handles" / "p1.json", json.dumps({"pid": 999999, "task_id": "p1"}))
    _write(tasks / "tmp" / "scratch.md", "not a task\n")
    _write(tasks / "hooks" / "chrome" / "pre_start.sh", "#!/bin/sh\n")
    _write(root / "router" / "audit.jsonl", "".join(f"{l}\n" for l in AUDIT))
    _write(root / "router" / "conversations" / "c.jsonl", "private to the router\n")
    _write(root / "continuity" / "active.json", CONTINUITY)
    _write(root / "delegations" / "example-mandate" / "events.jsonl", '{ "ts": "e1" }\n')
    _write(root / "delegations" / "example-mandate" / "shadow.jsonl", '{"ts": "s1", "ok": true}\n')
    _write(root / "delegations" / "quiet-mandate" / "events.jsonl", "")   # exists, empty
    monkeypatch.setenv(cut.ALLOW_ENV, "1")
    monkeypatch.setenv("SOLAR_RUNTIME_ROOT", str(root))
    from runtime_owner import claim_test_owner
    claim_test_owner(root, tmp_path / "workspace", monkeypatch=monkeypatch)
    return root


def quiet():
    return []


def _snapshot(root: Path) -> dict[str, str]:
    """What a rollback must give back (handles of dead processes are dropped)."""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_file() and not rel.startswith(("async-tasks/handles", "async-tasks/tmp",
                                                  "async-tasks/hooks", "router/conversations")):
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def _source_snapshot(root: Path) -> dict[str, str]:
    snap = _snapshot(root)
    return {k: v for k, v in snap.items()
            if k.startswith(("async-tasks/", "router/audit.jsonl", "continuity/active.json", "delegations/"))
            and ".migrated-" not in k}


# --- gate --------------------------------------------------------------------

def test_cutover_is_disabled_by_default(runtime, monkeypatch):
    monkeypatch.delenv(cut.ALLOW_ENV)
    with pytest.raises(cut.CutoverRefused, match="disabled"):
        cut.migrate(runtime, lister=quiet)
    assert st.read_format(runtime) is None


def test_cutover_imports_only_its_own_skill():
    source = _SCRIPT.read_text(encoding="utf-8")
    assert set(re.findall(r"skills/(solar-[a-z-]+)", source)) <= {"solar-router", "solar-async-tasks"}
    imports = set(re.findall(r"^import (\w+)|^from (\w+)", source, re.M))
    names = {a or b for a, b in imports}
    assert names <= {"__future__", "hashlib", "json", "os", "shutil", "sqlite3", "subprocess", "sys",
                     "tempfile", "time", "dataclasses", "pathlib", "typing", "solar_state", "argparse"}


# --- migrate -----------------------------------------------------------------

def test_migrate_moves_everything_into_the_base(runtime):
    before = _source_snapshot(runtime)
    result = cut.migrate(runtime, lister=quiet)

    assert st.read_format(runtime) == st.FORMAT_SQLITE
    assert result["tasks"] == {"archived": 1, "completed": 3, "draft": 1, "error": 1, "queued": 1}
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_get("r1")["status"] == "archived"                    # the folder wins
        assert "\nstatus: archived\n" in s.task_export("r1")
        assert s.task_get("p1")["log_path"] == "task-logs/parent-task.log"
        assert s.task_get("p1")["source_name"] == "parent-task.md"
        assert s.task_children("p1") == [{"child_id": "c1", "subtask_key": "a"},
                                         {"child_id": "c2", "subtask_key": "b"}]
        assert s.subtask_plan_text("p1") == '[\n  {"title": "A", "provider": "codex"}\n]'
        assert s.cancellation_ids() == ["q1"]
        assert s.audit_lines() == AUDIT
        assert s.continuity_text() == CONTINUITY
        assert s.delegation_event_lines("example-mandate", "events") == ['{ "ts": "e1" }']

    stamp = result["stamp"]
    holder = runtime / f"async-tasks.migrated-{stamp}"
    assert (holder / "completed" / "parent-task.md").is_file()
    assert (runtime / "async-tasks" / "tmp" / "scratch.md").is_file()              # stays
    assert (runtime / "async-tasks" / "hooks" / "chrome" / "pre_start.sh").is_file()  # stays
    assert not (runtime / "router" / "audit.jsonl").exists()
    assert (runtime / "router" / f"audit.jsonl.migrated-{stamp}").is_file()
    assert (runtime / "router" / "conversations" / "c.jsonl").is_file()           # private, stays
    assert (runtime / "continuity" / f"active.json.migrated-{stamp}").is_file()
    assert (runtime / "task-logs" / "orphan.log").read_text() == "a log without a task\n"

    copy = runtime / f"pre-state-{stamp}"
    assert _source_snapshot(copy) == before


def test_rollback_gives_back_the_original_tree(runtime):
    before = _source_snapshot(runtime)
    cut.migrate(runtime, lister=quiet)
    result = cut.rollback(runtime, lister=quiet)

    assert st.read_format(runtime) == st.FORMAT_FILES
    assert not st.db_path(runtime).exists()
    after = _source_snapshot(runtime)
    fixed = runtime / "async-tasks" / "archive" / "old-recurring.md"
    assert "\nstatus: archived\n" in fixed.read_text()          # the corrected status survives
    before.pop("async-tasks/archive/old-recurring.md")
    after.pop("async-tasks/archive/old-recurring.md")
    assert after == before
    assert Path(result["backup"], st.DB_NAME).is_file()


def test_migrate_after_a_rollback_works_again(runtime):
    cut.migrate(runtime, lister=quiet)
    cut.rollback(runtime, lister=quiet)
    result = cut.migrate(runtime, lister=quiet)
    assert result["already"] is False
    with st.session(runtime, auto_backup=False) as s:
        assert sum(s.counts()["tasks"].values()) == 7


@pytest.mark.parametrize("step", ["after-copy", "after-import", "after-place", "after-format"])
def test_a_migration_killed_at_any_step_completes_when_run_again(runtime, step):
    with pytest.raises(RuntimeError, match=step):
        cut.migrate(runtime, lister=quiet, _fail_at=step)
    if step != "after-format":
        assert st.read_format(runtime) != st.FORMAT_SQLITE
        with pytest.raises(st.StateUnavailable):
            with st.session(runtime):
                pass
        assert (runtime / "async-tasks" / "completed" / "parent-task.md").is_file()  # untouched

    cut.migrate(runtime, lister=quiet)
    assert st.read_format(runtime) == st.FORMAT_SQLITE
    with st.session(runtime, auto_backup=False) as s:
        assert s.counts()["tasks"] == {"archived": 1, "completed": 3, "draft": 1, "error": 1, "queued": 1}
        assert s.audit_lines() == AUDIT
    assert not (runtime / "async-tasks" / "completed").exists()
    assert not (runtime / ".state-import").exists()


def test_a_failed_verification_changes_nothing(runtime, monkeypatch):
    before = _source_snapshot(runtime)
    monkeypatch.setattr(cut, "_verify", lambda *a: ["export differs"])
    with pytest.raises(cut.CutoverRefused, match="nothing changed"):
        cut.migrate(runtime, lister=quiet)
    assert st.read_format(runtime) is None
    assert not st.db_path(runtime).exists()
    assert _source_snapshot(runtime) == before


def test_migrating_twice_only_finishes_what_is_pending(runtime):
    cut.migrate(runtime, lister=quiet)
    again = cut.migrate(runtime, lister=quiet)
    assert again["already"] is True and again["moved"] == []
    assert again["caught_up"] == {"tasks": 0, "logs": 0, "audit": 0, "mandate_events": 0,
                                  "warnings": []}


# --- what blocks a cutover ---------------------------------------------------

def test_an_active_task_blocks_the_migration(runtime):
    _write(runtime / "async-tasks" / "active" / "running.md", _task("a1", "active"))
    with pytest.raises(cut.CutoverRefused, match="running.md"):
        cut.migrate(runtime, wait=0.1, lister=quiet)
    assert st.read_format(runtime) is None


def test_a_live_executor_blocks_but_a_reused_pid_does_not(runtime):
    _write(runtime / "async-tasks" / "handles" / "q1.json", json.dumps({"pid": 4242, "task_id": "q1"}))
    live = lambda: [(4242, "python3 /x/core/skills/solar-async-tasks/scripts/execute_active.py f q1")]  # noqa: E731
    reused = lambda: [(4242, "/Applications/Some.app/Contents/MacOS/Some")]  # noqa: E731
    with pytest.raises(cut.CutoverRefused, match="executor running for task q1"):
        cut.migrate(runtime, wait=0.1, lister=live)
    assert cut.in_flight(runtime, reused) == []
    assert cut.migrate(runtime, wait=0.1, lister=reused)["already"] is False


def test_old_solar_code_still_running_blocks(runtime):
    running = lambda: [(77, "python3 /home/u/.local/share/solar/core/skills/solar-router/scripts/run_router.py")]  # noqa: E731
    with pytest.raises(cut.CutoverRefused, match="pid 77"):
        cut.migrate(runtime, wait=0.1, lister=running)


def test_rollback_refuses_to_overwrite_files(runtime):
    cut.migrate(runtime, lister=quiet)
    _write(runtime / "router" / "audit.jsonl", '{"event": "written after the migration"}\n')
    with pytest.raises(cut.CutoverRefused, match="router/audit.jsonl"):
        cut.rollback(runtime, lister=quiet)
    assert st.read_format(runtime) == st.FORMAT_SQLITE


def test_a_rollback_killed_during_export_leaves_the_base_as_truth(runtime):
    cut.migrate(runtime, lister=quiet)
    with pytest.raises(RuntimeError, match="after-export"):
        cut.rollback(runtime, lister=quiet, _fail_at="after-export")
    assert st.read_format(runtime) == st.FORMAT_SQLITE
    assert not list((runtime / "async-tasks").rglob("*.md")) or \
        all("tmp" in p.parts for p in (runtime / "async-tasks").rglob("*.md"))
    with st.session(runtime, auto_backup=False) as s:
        assert sum(s.counts()["tasks"].values()) == 7
    cut.rollback(runtime, lister=quiet)
    assert st.read_format(runtime) == st.FORMAT_FILES


# --- rehearsal ---------------------------------------------------------------

def test_rehearsal_verifies_without_touching_the_runtime(runtime, monkeypatch):
    monkeypatch.delenv(cut.ALLOW_ENV)          # a rehearsal does not need the gate
    before = {str(p.relative_to(runtime)): p.stat().st_mtime_ns for p in runtime.rglob("*")}
    result = cut.rehearse(runtime)
    after = {str(p.relative_to(runtime)): p.stat().st_mtime_ns for p in runtime.rglob("*")}
    assert result["ok"] and result["problems"] == []
    assert result["tasks"]["completed"] == 3 and result["audit"] == 2
    assert after == before


def test_cli(runtime, monkeypatch):
    rehearsal = subprocess.run([sys.executable, str(_SCRIPT), "--root", str(runtime), "rehearse"],
                               capture_output=True, text=True, timeout=60)
    assert rehearsal.returncode == 0, rehearsal.stderr
    assert json.loads(rehearsal.stdout)["ok"] is True
    env = {k: v for k, v in __import__("os").environ.items() if k != cut.ALLOW_ENV}
    refused = subprocess.run([sys.executable, str(_SCRIPT), "--root", str(runtime), "migrate"],
                             capture_output=True, text=True, timeout=60, env=env)
    assert refused.returncode == 2 and "disabled" in refused.stderr


def test_cli_migrate_prints_a_readable_line_before_the_json(runtime):
    done = subprocess.run([sys.executable, str(_SCRIPT), "--root", str(runtime), "migrate"],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    first_line, _, rest = done.stdout.partition("\n")
    assert first_line.startswith("Migrated 7 task(s)")
    assert json.loads(rest)["already"] is False

    again = subprocess.run([sys.executable, str(_SCRIPT), "--root", str(runtime), "migrate"],
                           capture_output=True, text=True, timeout=60)
    assert again.returncode == 0, again.stderr
    first_line, _, rest = again.stdout.partition("\n")
    assert first_line == "Already migrated. Nothing new to bring in."
    assert json.loads(rest)["already"] is True


def test_rehearsal_leaves_no_scratch_behind(runtime, monkeypatch, tmp_path):
    scratch_root = tmp_path / "tmp"
    scratch_root.mkdir()
    monkeypatch.setattr(cut.tempfile, "tempdir", str(scratch_root))
    assert cut.rehearse(runtime)["ok"]
    assert list(scratch_root.iterdir()) == []


# --- review round 1: fail-closed resume, catch-up, killed rollback, detection --

def _kill(runtime: Path, fn: str, step: str) -> int:
    code = (f"import sys; sys.path.insert(0, {str(_SCRIPT.parent)!r}); import solar_state_cutover as c; "
            f"c.{fn}({str(runtime)!r}, lister=lambda: [], _fail_at='kill:{step}')")
    env = dict(__import__("os").environ, **{cut.ALLOW_ENV: "1", "SOLAR_RUNTIME_ROOT": str(runtime)})
    return subprocess.run([sys.executable, "-c", code], env=env, timeout=120).returncode


@pytest.mark.parametrize("breakage", ["no-marker", "no-base", "old-schema"])
def test_a_sqlite_format_is_not_trusted_blindly(runtime, breakage):
    with pytest.raises(RuntimeError):
        cut.migrate(runtime, lister=quiet, _fail_at="after-format")
    if breakage == "no-marker":
        (runtime / cut.MARKER_NAME).unlink()
    elif breakage == "no-base":
        st.db_path(runtime).unlink()
    else:
        import sqlite3
        conn = sqlite3.connect(st.db_path(runtime))
        conn.execute("PRAGMA user_version = 1")
        conn.close()
    with pytest.raises(cut.CutoverRefused, match="refusing|schema"):
        cut.migrate(runtime, lister=quiet)
    assert (runtime / "async-tasks" / "completed" / "parent-task.md").is_file()   # nothing moved


V6_TABLES = ("reservation_resources", "reservation_scopes", "execution_reservations",
             "task_authorizations", "claim_waits", "async_policy")


def _downgrade(runtime: Path, to: int) -> None:
    """The base a release behind this code would have left, rows kept. `to` is 5 (before the
    reservations: the six tables of the last migration are gone) or 4 (before that, without the
    `queued -> draft` row the v5 migration inserted). Older bases are modelled with _v1_base."""
    assert to in (4, 5), "model older bases with _v1_base or a real dump"
    conn = sqlite3.connect(st.db_path(runtime))
    for table in ("task_input_questions", "continuation_messages", "continuation_receipts", "continuations", "token_observations", "token_attempts", "execution_lifecycle", "execution_groups", "execution_cleanup_holds", *V6_TABLES):
        conn.execute(f"DROP TABLE {table}")
    if to == 4:
        conn.execute("DELETE FROM transitions WHERE from_status = 'queued' AND to_status = 'draft'")
    conn.execute(f"PRAGMA user_version = {to}")
    conn.commit()
    conn.close()


def _v1_base(runtime: Path) -> None:
    """Replace the base with one at schema v1, the first migration and its seed only."""
    path = st.db_path(runtime)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    for statement in st._statements(st.MIGRATIONS[0]):
        conn.execute(statement)
    conn.executemany("INSERT INTO statuses (name) VALUES (?)", [(name,) for name in st.STATUSES])
    conn.executemany("INSERT INTO transitions VALUES (?, ?)", st.TRANSITIONS)
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


def _schema(runtime: Path) -> tuple:
    conn = sqlite3.connect(st.db_path(runtime))
    try:
        return (st._schema_version(conn),
                {row[0] for row in conn.execute("SELECT name FROM sqlite_master")},
                set(conn.execute("SELECT from_status, to_status FROM transitions")))
    finally:
        conn.close()


def _backups(runtime: Path) -> list:
    return list(runtime.rglob("state-v*-to-v*.sqlite"))


def test_a_migrated_base_behind_in_schema_is_upgraded_not_refused(runtime):
    """`solar client update` after a release that adds a migration: format already sqlite."""
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 4)
    assert ("queued", "draft") not in _schema(runtime)[2]
    assert cut.migrate(runtime, lister=quiet)["already"] is True
    version, _, transitions = _schema(runtime)
    assert version == st.SCHEMA_VERSION and ("queued", "draft") in transitions
    conn = sqlite3.connect(st.db_path(runtime))
    try:
        assert conn.execute("SELECT count(*) FROM tasks").fetchone()[0] > 0     # rows kept
    finally:
        conn.close()
    assert len(_backups(runtime)) == 1
    assert cut.migrate(runtime, lister=quiet)["already"] is True    # a second run changes nothing
    assert len(_backups(runtime)) == 1


def test_a_base_several_versions_behind_is_brought_to_the_current_one(runtime):
    cut.migrate(runtime, lister=quiet)
    _v1_base(runtime)
    assert _schema(runtime)[0] == 1
    assert cut.migrate(runtime, lister=quiet)["already"] is True
    version, tables, transitions = _schema(runtime)
    assert version == st.SCHEMA_VERSION and ("queued", "draft") in transitions
    assert {"tasks", "task_events", "audit", "continuity"} <= tables
    assert [path.name.startswith(f"state-v1-to-v{st.SCHEMA_VERSION}-") for path in _backups(runtime)] == [True]


def test_a_failing_migration_leaves_the_base_as_it_was(runtime, monkeypatch):
    cut.migrate(runtime, lister=quiet)
    _v1_base(runtime)
    before = _schema(runtime)
    broken = st.MIGRATIONS[:-1] + ("CREATE TABLE half_done (x); THIS IS NOT SQL",)
    monkeypatch.setattr(st, "MIGRATIONS", broken)
    with pytest.raises(cut.CutoverRefused, match="could not be upgraded"):
        cut.migrate(runtime, lister=quiet)
    assert _schema(runtime) == before           # no version applied, not even the ones before the bad one
    assert _backups(runtime) == []              # and no copy of a base nothing changed was left


@pytest.mark.parametrize("error", [st.StateError("boom"), sqlite3.OperationalError("boom")])
def test_an_upgrade_that_raises_is_a_refusal_and_moves_nothing(runtime, monkeypatch, error):
    with pytest.raises(RuntimeError):
        cut.migrate(runtime, lister=quiet, _fail_at="after-format")
    _downgrade(runtime, 4)

    def boom(self):
        raise error
    monkeypatch.setattr(st.Cutover, "upgrade_schema", boom)
    with pytest.raises(cut.CutoverRefused, match="could not be upgraded"):
        cut.migrate(runtime, lister=quiet)
    assert (runtime / "async-tasks" / "completed" / "parent-task.md").is_file()   # nothing moved


class _Watched:
    """A read-only connection that counts the integrity checks and can report damage."""
    def __init__(self, conn, seen, damaged=False):
        self._conn, self._seen, self._damaged = conn, seen, damaged

    def execute(self, sql, *args):
        if sql == "PRAGMA integrity_check":
            self._seen.append(sql)
            if self._damaged:
                return self._conn.execute("SELECT 'row 1 missing from index'")
        return self._conn.execute(sql, *args)

    def close(self):
        self._conn.close()


def test_a_base_that_fails_its_integrity_check_is_not_upgraded(runtime, monkeypatch):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 4)
    upgraded, checks = [], []
    real = sqlite3.connect
    with monkeypatch.context() as m:
        m.setattr(st.Cutover, "upgrade_schema", lambda self: upgraded.append(1))
        m.setattr(cut.sqlite3, "connect",
                  lambda *a, **k: _Watched(real(*a, **k), checks, damaged=True))
        with pytest.raises(cut.CutoverRefused, match="schema"):
            cut.migrate(runtime, lister=quiet)
    assert checks, "the integrity check never ran"
    assert upgraded == [] and _schema(runtime)[0] == 4


class _Untouched:
    """A cutover that fails the test if anything calls it."""
    def __getattr__(self, name):
        raise AssertionError(f"the cutover was used ({name}) for a base that needed nothing")


def test_a_base_that_is_up_to_date_is_not_integrity_checked_by_the_upgrade_step(runtime, monkeypatch):
    cut.migrate(runtime, lister=quiet)
    checks = []
    real = sqlite3.connect
    with monkeypatch.context() as m:
        m.setattr(cut.sqlite3, "connect", lambda *a, **k: _Watched(real(*a, **k), checks))
        cut._upgrade_older_schema(st.db_path(runtime), _Untouched())
    assert checks == []


def test_a_broken_base_is_refused_without_waiting_for_the_runtime_to_go_quiet(runtime):
    cut.migrate(runtime, lister=quiet)
    (runtime / cut.MARKER_NAME).unlink()

    def busy():
        raise AssertionError("waited before refusing a base that has no marker")
    with pytest.raises(cut.CutoverRefused, match="marker"):
        cut.migrate(runtime, lister=busy)


def test_the_upgrade_waits_for_quiet_before_it_changes_the_base(runtime):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 4)
    with pytest.raises(cut.CutoverRefused, match="still running"):
        cut.migrate(runtime, wait=0.1, lister=lambda: [(4242, "python3 execute_active.py")])
    assert _schema(runtime)[0] == 4


def test_no_migration_needs_to_run_outside_a_transaction():
    """`upgrade_schema` applies every version in one transaction, a new base included."""
    for number, migration in enumerate(st.MIGRATIONS, 1):
        for statement in st._statements(migration):
            head = statement.lstrip().split(None, 1)[0].upper()
            assert head not in {"VACUUM", "PRAGMA", "BEGIN", "COMMIT", "ROLLBACK", "ATTACH"}, \
                f"migration v{number} has a {head} statement that cannot run in a transaction"


def test_a_base_ahead_of_this_code_is_still_refused(runtime):
    cut.migrate(runtime, lister=quiet)
    conn = sqlite3.connect(st.db_path(runtime))
    conn.execute(f"PRAGMA user_version = {st.SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    with pytest.raises(cut.CutoverRefused, match="schema"):
        cut.migrate(runtime, lister=quiet)


def test_a_resumed_migration_brings_in_what_old_code_wrote_meanwhile(runtime):
    with pytest.raises(RuntimeError):
        cut.migrate(runtime, lister=quiet, _fail_at="after-format")
    _write(runtime / "async-tasks" / "queued" / "late.md", _task("late1", "queued"))
    _write(runtime / "async-tasks" / "logs" / "late.log", "late log\n")
    with (runtime / "router" / "audit.jsonl").open("a") as fh:
        fh.write('{"event": "late", "ts": "t3"}\n')
    result = cut.migrate(runtime, lister=quiet)
    assert result["caught_up"] == {"tasks": 1, "logs": 1, "audit": 1, "mandate_events": 0,
                                   "warnings": []}
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_get("late1")["log_path"] == "task-logs/late.log"
        assert s.audit_lines()[-1] == '{"event": "late", "ts": "t3"}'
    assert not (runtime / "async-tasks" / "queued").exists()


def test_a_completed_migration_tolerates_a_part_recreated_empty_afterward(runtime):
    """`ensure_dirs` (or a stale process) can rebuild an empty `async-tasks/<part>`
    after a migration already moved it aside. A resume must not try a directory-
    level replace onto the holder it already filled — reproduces the ENOTEMPTY
    crash seen against a live runtime on 2026-09-26."""
    cut.migrate(runtime, lister=quiet)
    holder = next(runtime.glob("async-tasks.migrated-*"))
    assert (holder / "queued").is_file() is False and (holder / "queued").is_dir()
    (runtime / "async-tasks" / "queued").mkdir(parents=True)   # recreated, empty

    result = cut.migrate(runtime, lister=quiet)

    assert result["already"] is True
    assert not (runtime / "async-tasks" / "queued").exists()
    assert [p.name for p in (holder / "queued").iterdir()] == ["queued-one.md"]


def test_a_recreated_part_merges_new_files_instead_of_failing(runtime):
    """The recreated folder is not always empty: old code can also drop a new
    file into it before the resume runs. That file must reach the holder, not
    be lost to the same ENOTEMPTY failure."""
    cut.migrate(runtime, lister=quiet)
    holder = next(runtime.glob("async-tasks.migrated-*"))
    _write(runtime / "async-tasks" / "error" / "second.md", _task("e2", "error"))

    result = cut.migrate(runtime, lister=quiet)

    assert result["already"] is True
    assert not (runtime / "async-tasks" / "error").exists()
    assert {p.name for p in (holder / "error").iterdir()} == {"broken.md", "second.md"}
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_get("e2")["status"] == "error"


def _without_sqlite_sidecars(tree: dict) -> dict:
    return {rel: kind for rel, kind in tree.items()
            if not rel.endswith(("-wal", "-shm"))}


def test_a_finished_migration_leaves_later_base_changes_alone(runtime):
    """The fixture runtime, never the machine one. Files already set aside stay there."""
    cut.migrate(runtime, lister=quiet)
    holder = next(runtime.glob("async-tasks.migrated-*"))
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_transition("q1", "error", expected_from="queued") == "queued"
        s.task_record("q1", log_path="task-logs/q1.log")
    _write(runtime / "task-logs" / "q1.log", "born after the migration\n")
    before = _without_sqlite_sidecars(_inventory(runtime))
    aside_before = _inventory(holder)

    result = cut.migrate(runtime, lister=quiet)

    assert result["already"] is True
    assert result["moved"] == []
    assert result["caught_up"] == {"tasks": 0, "logs": 0, "audit": 0,
                                   "mandate_events": 0, "warnings": []}
    assert _without_sqlite_sidecars(_inventory(runtime)) == before
    assert _inventory(holder) == aside_before
    assert not (runtime / "async-tasks" / "error").exists()
    assert not (runtime / "async-tasks" / "logs").exists()
    assert (runtime / "task-logs" / "q1.log").read_text() == "born after the migration\n"
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_get("q1")["status"] == "error"
        assert s.task_get("q1")["log_path"] == "task-logs/q1.log"


def test_an_interrupted_migration_still_refuses_a_real_file_change(runtime):
    _resume_setup(runtime)
    live = runtime / "async-tasks" / "completed" / "parent-task.md"
    assert live.is_file()
    _write(live, _task("p1", "completed", title="Rewritten"))
    with pytest.raises(cut.CutoverRefused, match="decide by hand") as caught:
        cut.migrate(runtime, lister=quiet)
    assert "parent-task.md changed after the migration" in str(caught.value)
    assert not list(runtime.glob("async-tasks.migrated-*"))
    assert live.is_file()
    assert "Rewritten" in live.read_text(encoding="utf-8")


def test_a_source_deleted_before_the_move_is_still_refused(tmp_path, monkeypatch):
    """Only an audit file, killed before the move, then the file is deleted.

    Nothing live remains, and nothing was set aside. That is not a finished
    migration: the resume still refuses the missing source.
    """
    root = tmp_path / "runtime"
    _write(root / "router" / "audit.jsonl", "".join(f"{line}\n" for line in AUDIT))
    monkeypatch.setenv(cut.ALLOW_ENV, "1")
    monkeypatch.setenv("SOLAR_RUNTIME_ROOT", str(root))
    from runtime_owner import claim_test_owner
    claim_test_owner(root, tmp_path / "workspace", monkeypatch=monkeypatch)
    with pytest.raises(RuntimeError):
        cut.migrate(root, lister=quiet, _fail_at="after-format")
    (root / "router" / "audit.jsonl").unlink()
    marker = json.loads((root / cut.MARKER_NAME).read_text())
    assert marker.get("moved") is not True
    assert not cut._legacy_files_in_place(root)
    with pytest.raises(cut.CutoverRefused, match="router/audit.jsonl is neither in place nor set aside"):
        cut.migrate(root, lister=quiet)
    assert not list(root.glob("**/*migrated-*"))


def test_one_aside_file_is_not_a_finished_move(tmp_path, monkeypatch):
    """Killed before the move, then only the audit is set aside and continuity is deleted.

    The original list still names continuity. That is not a finished move,
    and the check does not read the current base.
    """
    root = tmp_path / "runtime"
    _write(root / "router" / "audit.jsonl", "".join(f"{line}\n" for line in AUDIT))
    _write(root / "continuity" / "active.json", CONTINUITY)
    monkeypatch.setenv(cut.ALLOW_ENV, "1")
    monkeypatch.setenv("SOLAR_RUNTIME_ROOT", str(root))
    from runtime_owner import claim_test_owner
    claim_test_owner(root, tmp_path / "workspace", monkeypatch=monkeypatch)
    with pytest.raises(RuntimeError):
        cut.migrate(root, lister=quiet, _fail_at="after-format")
    stamp = json.loads((root / cut.MARKER_NAME).read_text())["stamp"]
    audit = root / "router" / "audit.jsonl"
    audit.rename(audit.with_name(f"audit.jsonl.migrated-{stamp}"))
    (root / "continuity" / "active.json").unlink()
    assert not cut._legacy_files_in_place(root)
    assert cut._move_finished(root, stamp) is False
    with pytest.raises(cut.CutoverRefused, match="continuity/active.json is neither in place nor set aside"):
        cut.migrate(root, lister=quiet)
    assert json.loads((root / cut.MARKER_NAME).read_text()).get("moved") is not True


def test_an_interrupted_marker_write_keeps_the_previous_marker(runtime, monkeypatch):
    cut.migrate(runtime, lister=quiet)
    marker = runtime / cut.MARKER_NAME
    previous = marker.read_text(encoding="utf-8")
    stamp = json.loads(previous)["stamp"]

    def killed_replace(*_args, **_kwargs):
        raise OSError("killed during replace")

    monkeypatch.setattr(cut.os, "replace", killed_replace)
    with pytest.raises(OSError, match="killed during replace"):
        cut._write_marker(marker, json.dumps({"stamp": stamp, "moved": True, "broken": True}))
    assert marker.read_text(encoding="utf-8") == previous
    assert not list(marker.parent.glob(".state-migration.json.*.tmp"))
    assert cut._check_migrated_base(runtime) == stamp


def test_an_older_marker_still_settles_when_the_aside_names_exist(runtime):
    """A migration that finished before `moved` was recorded. The aside names
    are the evidence. The base may already have drifted."""
    cut.migrate(runtime, lister=quiet)
    marker_path = runtime / cut.MARKER_NAME
    stamp = json.loads(marker_path.read_text())["stamp"]
    marker_path.write_text(json.dumps({"stamp": stamp}), encoding="utf-8")
    holder = next(runtime.glob("async-tasks.migrated-*"))
    aside_before = _inventory(holder)
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_transition("q1", "error", expected_from="queued") == "queued"
    result = cut.migrate(runtime, lister=quiet)
    assert result["already"] is True
    assert result["moved"] == []
    assert _inventory(holder) == aside_before
    assert json.loads(marker_path.read_text()) == {"stamp": stamp, "moved": True}
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_get("q1")["status"] == "error"


def test_foreign_metadata_does_not_reopen_catch_up(runtime):
    cut.migrate(runtime, lister=quiet)
    holder = next(runtime.glob("async-tasks.migrated-*"))
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_transition("q1", "error", expected_from="queued") == "queued"
    queued = runtime / "async-tasks" / "queued"
    queued.mkdir()
    (queued / ".DS_Store").write_bytes(b"\x00\x00")
    aside_before = _inventory(holder)
    result = cut.migrate(runtime, lister=quiet)
    assert result["already"] is True
    assert result["moved"] == []
    assert result["caught_up"] == {"tasks": 0, "logs": 0, "audit": 0,
                                   "mandate_events": 0, "warnings": []}
    assert _inventory(holder) == aside_before
    assert not (holder / "queued" / ".DS_Store").exists()
    assert (queued / ".DS_Store").is_file()
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_get("q1")["status"] == "error"


def test_a_resumed_migration_refuses_a_rewritten_audit(runtime):
    with pytest.raises(RuntimeError):
        cut.migrate(runtime, lister=quiet, _fail_at="after-format")
    _write(runtime / "router" / "audit.jsonl", '{"event": "something else"}\n')
    with pytest.raises(cut.CutoverRefused, match="not a plain continuation"):
        cut.migrate(runtime, lister=quiet)
    assert (runtime / "router" / "audit.jsonl").is_file()


def test_a_resumed_migration_waits_for_running_code(runtime):
    with pytest.raises(RuntimeError):
        cut.migrate(runtime, lister=quiet, _fail_at="after-format")
    running = lambda: [(5, "python3 core/skills/solar-router/scripts/run_router.py")]  # noqa: E731
    with pytest.raises(cut.CutoverRefused, match="pid 5"):
        cut.migrate(runtime, wait=0.1, lister=running)


@pytest.mark.parametrize("step", ["after-export", "mid-place", "after-format"])
def test_a_rollback_killed_for_real_completes_when_run_again(runtime, step):
    before = _source_snapshot(runtime)
    cut.migrate(runtime, lister=quiet)
    assert _kill(runtime, "rollback", step) == 9
    cut.rollback(runtime, lister=quiet)
    assert st.read_format(runtime) == st.FORMAT_FILES
    assert not st.db_path(runtime).exists()
    assert not (runtime / cut.ROLLBACK_MARKER).exists()
    assert not (runtime / cut.ROLLBACK_STAGING).exists()
    after = _source_snapshot(runtime)
    before.pop("async-tasks/archive/old-recurring.md")
    after.pop("async-tasks/archive/old-recurring.md")
    assert after == before


def test_a_killed_rollback_never_deletes_a_file_someone_changed(runtime):
    cut.migrate(runtime, lister=quiet)
    assert _kill(runtime, "rollback", "mid-place") == 9
    planned = json.loads((runtime / cut.ROLLBACK_MARKER).read_text())["planned"]
    placed = next(rel for rel in planned if (runtime / rel).is_file())
    (runtime / placed).write_text("edited by hand after the kill\n")
    with pytest.raises(cut.CutoverRefused, match="changed since"):
        cut.rollback(runtime, lister=quiet)
    assert (runtime / placed).read_text() == "edited by hand after the kill\n"


def test_a_migration_killed_for_real_completes_when_run_again(runtime):
    assert _kill(runtime, "migrate", "after-place") == 9
    cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as s:
        assert sum(s.counts()["tasks"].values()) == 7


@pytest.mark.parametrize("cmd", [
    "python3 core/skills/solar-router/scripts/run_router.py",
    "bash skills/solar-async-tasks/scripts/start_next.sh",
    "python3 run_router.py",
    "bash ./run_worker.sh",
    "bash create.sh",
    "bash task_lib.sh",
    "bash start_next.sh",
    "bash activate.sh",
    "bash complete.sh",
    "bash approve.sh",
    "bash requeue_from_error.sh",
    "python3 task_cancel.py",
    "bash reconcile_router_audit.sh",
    "python3 continuity_cli.py",
    "python3 delegation_ctl.py",
])
def test_old_code_is_seen_however_it_was_called(runtime, cmd):
    assert cut.in_flight(runtime, lambda: [(9, cmd)])


@pytest.mark.parametrize("pid", ["abc", None, "", [1]])
def test_a_malformed_handle_is_ignored_not_fatal(runtime, pid):
    _write(runtime / "async-tasks" / "handles" / "bad.json", json.dumps({"pid": pid, "task_id": "q1"}))
    assert cut.in_flight(runtime, quiet) == []


# --- review round 2: containment, catch-up compares, marker integrity ---------

def _resume_setup(runtime):
    with pytest.raises(RuntimeError):
        cut.migrate(runtime, lister=quiet, _fail_at="after-format")


def test_a_rollback_never_writes_outside_the_runtime(runtime, tmp_path):
    cut.migrate(runtime, lister=quiet)
    # The API refuses such an id, so put it in the base the hard way: the cutover
    # must not trust what it reads either.
    with st.session(runtime, auto_backup=False) as s:
        s.task_create([("title", '"escape"')], task_id="escape", status="draft")
        s.conn.execute("UPDATE tasks SET source_name = ? WHERE id = 'escape'",
                       ("../../../../escaped.md",))
    with pytest.raises(cut.CutoverRefused, match="leaves the runtime"):
        cut.rollback(runtime, lister=quiet)
    assert not (tmp_path.parent / "escaped.md").exists()
    assert not list(tmp_path.glob("**/escaped.md"))
    assert st.read_format(runtime) == st.FORMAT_SQLITE


def test_a_rollback_refuses_two_rows_writing_the_same_file(runtime):
    cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as s:
        s.task_create([("title", '"one"')], task_id="one", status="draft")
        s.task_create([("title", '"two"')], task_id="two", status="draft")
        s.conn.execute("UPDATE tasks SET source_name = 'clash.md' WHERE id IN ('one', 'two')")
    with pytest.raises(cut.CutoverRefused, match="same file"):
        cut.rollback(runtime, lister=quiet)
    assert st.read_format(runtime) == st.FORMAT_SQLITE


@pytest.mark.parametrize("break_it, message", [
    (lambda r: _write(r / "async-tasks" / "completed" / "parent-task.md",
                      _task("p1", "completed", title="Rewritten")), "parent-task.md changed"),
    (lambda r: _write(r / "async-tasks" / "logs" / "parent-task.log", "log of the parent\nmore\n"),
     "log parent-task.log differs"),
    (lambda r: _write(r / "async-tasks" / "subtasks" / "p1.json", "[]"), "subtask plan p1.json changed"),
    (lambda r: _write(r / "router" / "audit.jsonl", ""), "router/audit.jsonl is not a plain continuation"),
    (lambda r: (r / "router" / "audit.jsonl").unlink(),
     "router/audit.jsonl is neither in place nor set aside"),
    (lambda r: _write(r / "delegations" / "example-mandate" / "events.jsonl", ""),
     "delegations/example-mandate/events.jsonl is not a plain continuation"),
    (lambda r: _write(r / "continuity" / "active.json", '{"active_task": "other"}'),
     "continuity/active.json changed"),
])
def test_a_resumed_migration_refuses_files_that_changed(runtime, break_it, message):
    _resume_setup(runtime)
    break_it(runtime)
    with pytest.raises(cut.CutoverRefused, match="decide by hand") as caught:
        cut.migrate(runtime, lister=quiet)
    assert message in str(caught.value)
    assert (runtime / "async-tasks" / "completed").is_dir()     # nothing was moved aside


def test_a_late_task_keeps_its_children(runtime):
    _resume_setup(runtime)
    _write(runtime / "async-tasks" / "queued" / "late-parent.md",
           _task("lp", "queued", 'subtask_ids: "x=c1"\n'))
    result = cut.migrate(runtime, lister=quiet)
    assert result["caught_up"]["tasks"] == 1
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_children("lp") == [{"child_id": "c1", "subtask_key": "x"}]


def test_a_late_task_pointing_at_nothing_is_reported_not_linked(runtime):
    _resume_setup(runtime)
    _write(runtime / "async-tasks" / "queued" / "late-parent.md",
           _task("lp", "queued", 'subtask_ids: "x=ghost"\n'))
    result = cut.migrate(runtime, lister=quiet)
    assert result["caught_up"]["warnings"] == ["lp: child 'ghost' is not among the tasks"]


@pytest.mark.parametrize("marker, message", [
    ("not json at all", "unreadable"),
    ('{"other": 1}', "unreadable"),
    ('{"stamp": ""}', "no stamp"),
    ('{"stamp": 7}', "no stamp"),
])
def test_a_corrupt_migration_marker_refuses(runtime, marker, message):
    _resume_setup(runtime)
    _write(runtime / cut.MARKER_NAME, marker)
    with pytest.raises(cut.CutoverRefused, match=message):
        cut.migrate(runtime, lister=quiet)
    assert (runtime / "async-tasks" / "completed" / "parent-task.md").is_file()


def test_a_base_that_lost_a_table_refuses(runtime):
    _resume_setup(runtime)
    import sqlite3
    conn = sqlite3.connect(st.db_path(runtime))
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("DROP TABLE subtask_plans")
    conn.close()
    with pytest.raises(cut.CutoverRefused, match="missing tables: subtask_plans"):
        cut.migrate(runtime, lister=quiet)


def test_a_late_child_of_an_existing_parent_gets_linked(runtime):
    """The parent already named the child at the first import; the child file
    shows up only on the resume. The link has to be created then."""
    _write(runtime / "async-tasks" / "completed" / "parent-task.md",
           _task("p1", "completed", 'subtask_ids: "a=c1,b=c2,c=late1"\n', "Parent"))
    _resume_setup(runtime)
    with st.session(runtime, auto_backup=False) as s:
        assert [row["child_id"] for row in s.task_children("p1")] == ["c1", "c2"]
    _write(runtime / "async-tasks" / "queued" / "late.md", _task("late1", "queued"))
    cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_children("p1") == [
            {"child_id": "c1", "subtask_key": "a"},
            {"child_id": "c2", "subtask_key": "b"},
            {"child_id": "late1", "subtask_key": "c"},
        ]


def test_a_refused_resume_still_links_the_late_parent_on_the_next_run(runtime):
    """A late parent is stored before the refusal. The next run must still link it."""
    _resume_setup(runtime)
    _write(runtime / "async-tasks" / "queued" / "late-parent.md",
           _task("lp", "queued", 'subtask_ids: "x=c1"\n'))
    _write(runtime / "async-tasks" / "completed" / "parent-task.md",
           _task("p1", "completed", title="Rewritten"))
    with pytest.raises(cut.CutoverRefused, match="decide by hand"):
        cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as s:
        (runtime / "async-tasks" / "completed" / "parent-task.md").write_text(
            s.task_export("p1"), encoding="utf-8")
    cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as s:
        assert s.task_children("lp") == [{"child_id": "c1", "subtask_key": "x"}]


def test_a_stamp_that_leaves_the_runtime_refuses(runtime):
    _resume_setup(runtime)
    _write(runtime / cut.MARKER_NAME, json.dumps({"stamp": "../../../escaped"}))
    outside = runtime.parent / "escaped"
    with pytest.raises(cut.CutoverRefused, match="stamp"):
        cut.migrate(runtime, lister=quiet)
    assert not outside.exists()
    assert not (runtime / "escaped").exists()
    assert (runtime / "async-tasks" / "completed" / "parent-task.md").is_file()


def test_an_unreadable_base_refuses(runtime):
    _resume_setup(runtime)
    st.db_path(runtime).write_bytes(b"this is not a sqlite database")
    with pytest.raises(cut.CutoverRefused, match="unreadable"):
        cut.migrate(runtime, lister=quiet)
    assert (runtime / "async-tasks" / "completed" / "parent-task.md").is_file()


def test_a_deleted_continuity_file_refuses_the_resume(runtime):
    _resume_setup(runtime)
    (runtime / "continuity" / "active.json").unlink()
    with pytest.raises(cut.CutoverRefused, match="continuity/active.json is neither in place nor set aside"):
        cut.migrate(runtime, lister=quiet)
    assert (runtime / "async-tasks" / "completed").is_dir()


def test_a_continuity_file_already_set_aside_is_not_a_deletion(runtime):
    _resume_setup(runtime)
    stamp = json.loads((runtime / cut.MARKER_NAME).read_text())["stamp"]
    src = runtime / "continuity" / "active.json"
    src.rename(src.with_name(f"active.json.migrated-{stamp}"))
    assert cut.migrate(runtime, lister=quiet)["already"] is True


def test_a_source_already_set_aside_is_not_a_deletion(runtime):
    _resume_setup(runtime)
    stamp = json.loads((runtime / cut.MARKER_NAME).read_text())["stamp"]
    src = runtime / "router" / "audit.jsonl"
    src.rename(src.with_name(f"audit.jsonl.migrated-{stamp}"))
    assert cut.migrate(runtime, lister=quiet)["already"] is True


def test_an_empty_audit_file_comes_back_on_rollback(runtime):
    audit = runtime / "router" / "audit.jsonl"
    audit.write_text("", encoding="utf-8")
    cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as s:
        assert s.audit_lines() == []
        assert s.audit_file_present()
    cut.rollback(runtime, lister=quiet)
    assert audit.is_file()
    assert audit.read_bytes() == b""


def test_a_corrupt_rollback_marker_refuses(runtime):
    cut.migrate(runtime, lister=quiet)
    assert _kill(runtime, "rollback", "mid-place") == 9
    _write(runtime / cut.ROLLBACK_MARKER, "{oops")
    with pytest.raises(cut.CutoverRefused, match="rollback marker is unreadable"):
        cut.rollback(runtime, lister=quiet)


def test_a_finished_rollback_deletes_the_cutover_marker(tmp_path):
    base = tmp_path / "runtime"
    base.mkdir()
    (base / st.CUTOVER_MARKER).write_text('{"identity": "x"}\n', encoding="utf-8")
    cut._finish_rollback(base)
    assert not (base / st.CUTOVER_MARKER).exists()


def _inventory(root: Path) -> dict:
    found = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[rel] = ("symlink", os.readlink(path))
        elif path.is_dir():
            found[rel] = ("dir",)
        elif path.is_file():
            found[rel] = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
    return found


def _console():
    scripts = Path(st.__file__).resolve().parents[2] / "solar-app" / "scripts"
    if str(scripts) not in sys.path:
        sys.path.insert(0, str(scripts))
    import console_data
    return console_data


def test_a_console_read_creates_nothing(runtime, monkeypatch):
    cut.migrate(runtime, lister=quiet)
    console = _console()
    monkeypatch.setattr(console, "port_taken_by_other", lambda port=9000: False)
    before = _inventory(runtime)
    workspace = Path(os.environ["SOLAR_WORKSPACE"])
    import runtime_views
    with st.read_session(runtime) as store:
        runtime_views.console_tasks(store)
        runtime_views.console_executions(store)
        runtime_views.console_continuity(store)
        runtime_views.console_mandate_events(store)
        runtime_views.console_last_activity(store)
    console.health(workspace)
    console.tasks(workspace)
    console.executions(workspace)
    console.continuity(workspace)
    console.mandates(workspace)
    console.ides(workspace)
    console.ingress(workspace)
    console.requester(workspace)
    assert _inventory(runtime) == before
    assert not (runtime / st.BACKUP_DIR).exists()


def test_a_read_does_not_proceed_during_a_cutover(runtime):
    cut.migrate(runtime, lister=quiet)
    started = threading.Event()
    release = threading.Event()

    def hold():
        with st.cutover(runtime):
            started.set()
            assert release.wait(5)

    thread = threading.Thread(target=hold)
    thread.start()
    assert started.wait(2)
    before = _inventory(runtime)
    with pytest.raises(st.StateBusy):
        with st.read_session(runtime, timeout=0.2) as store:
            raise AssertionError(store.console_task_counts())
    assert _inventory(runtime) == before
    release.set()
    thread.join(5)
    assert not thread.is_alive()


def test_a_missing_lock_is_refused_without_creating_it(root):
    with pytest.raises(st.StateUnavailable, match="state.lock"):
        with st.read_session(root, timeout=0.2):
            pass
    assert _inventory(root) == {}


def test_a_missing_owner_format_or_schema_is_refused_without_new_files(ready):
    owner = ready / st.OWNER_NAME
    saved_owner = owner.read_bytes()
    owner.unlink()
    before = _inventory(ready)
    with pytest.raises(st.StateUnavailable, match="owner"):
        with st.read_session(ready, timeout=0.2):
            pass
    assert _inventory(ready) == before
    owner.write_bytes(saved_owner)

    fmt = ready / st.FORMAT_NAME
    saved_fmt = fmt.read_bytes()
    fmt.unlink()
    before = _inventory(ready)
    with pytest.raises(st.StateUnavailable, match="format"):
        with st.read_session(ready, timeout=0.2):
            pass
    assert _inventory(ready) == before
    fmt.write_bytes(saved_fmt)

    with st.session(ready, auto_backup=False) as store:
        store.conn.execute("PRAGMA user_version=0")
        store.conn.commit()
    before = _inventory(ready)
    with pytest.raises(st.StateUnavailable, match="schema"):
        with st.read_session(ready, timeout=0.2):
            pass
    assert _inventory(ready) == before


# --- reservations migration (v6): every source version, backup, resume, refusals, apply ------

def _base_at(runtime: Path, version: int) -> dict:
    """Replace the base with a real one at schema `version` (the migrations up to it and their
    seeds), holding a parent, a child with its link, an audit line and a mandate event. The
    rows only use columns that exist since v1, so every version can hold them."""
    path = st.db_path(runtime)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    for number in range(1, version + 1):
        for statement in st._statements(st.MIGRATIONS[number - 1]):
            conn.execute(statement)
        if number == 1:
            conn.executemany("INSERT INTO statuses (name) VALUES (?)", [(name,) for name in st.STATUSES])
            conn.executemany("INSERT INTO transitions VALUES (?, ?)", st.TRANSITIONS)
    pairs = lambda tid, extra=(): json.dumps([["id", f' "{tid}"'], ["title", f' "{tid}"'],  # noqa: E731
                                              ["status", " completed"]] + list(extra))
    rows = [("p1", pairs("p1")), ("c1", pairs("c1", [["parent_task_id", ' "p1"']]))]
    for tid, front in rows:
        conn.execute("INSERT INTO tasks (id, status, title, frontmatter, body) VALUES (?, 'completed', ?, ?, ?)",
                     (tid, tid, front, f"\n# {tid}\n"))
    conn.execute("INSERT INTO task_links (parent_id, child_id, subtask_key) VALUES ('p1', 'c1', 'k')")
    conn.execute("INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                 "VALUES ('p1', 't', NULL, 'completed', 'x')")
    conn.execute("INSERT INTO audit (ts, event, router_id, row) VALUES ('t', 'start', 'r1', '{\"event\":\"start\"}')")
    conn.execute("INSERT INTO delegation_events (mandate, stream, ts, row) VALUES ('m', 'events', 't', '{}')")
    conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()
    conn.close()
    return dict(tasks=2, links=1, events=1, audit=1, delegation=1)


def _counts(runtime: Path) -> dict:
    conn = sqlite3.connect(st.db_path(runtime))
    try:
        return dict(tasks=conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
                    links=conn.execute("SELECT COUNT(*) FROM task_links").fetchone()[0],
                    events=conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0],
                    audit=conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0],
                    delegation=conn.execute("SELECT COUNT(*) FROM delegation_events").fetchone()[0])
    finally:
        conn.close()


def _policy(runtime: Path) -> tuple:
    conn = sqlite3.connect(st.db_path(runtime))
    try:
        return tuple(conn.execute("SELECT revision, global_capacity, provider_capacity, "
                                  "exclusive_wait_seconds, enabled_reader_profiles FROM async_policy"))
    finally:
        conn.close()


INITIAL_POLICY = ((0, 1, "{}", 60, "[]"),)


@pytest.mark.parametrize("source", [1, 2, 3, 4, 5, 6])
def test_every_supported_source_version_reaches_the_reservations_schema(runtime, source):
    cut.migrate(runtime, lister=quiet)
    expected = _base_at(runtime, source)
    result = cut.migrate(runtime, lister=quiet)
    assert result["already"] is True
    assert _schema(runtime)[0] == st.SCHEMA_VERSION == 13
    assert _counts(runtime) == expected                              # tasks, links, audit, events kept
    assert _policy(runtime) == INITIAL_POLICY                        # capacity 1, nothing reserved
    conn = sqlite3.connect(st.db_path(runtime))
    try:
        assert conn.execute("SELECT COUNT(*) FROM execution_reservations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM task_authorizations").fetchone()[0] == 0
    finally:
        conn.close()
    backups = _backups(runtime)                                      # a copy of the old base first
    assert [p.name.startswith(f"state-v{source}-to-v{st.SCHEMA_VERSION}-") for p in backups] == [True]
    old = sqlite3.connect(f"file:{backups[0]}?mode=ro", uri=True)
    try:
        assert st._schema_version(old) == source
        assert old.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2
    finally:
        old.close()
    assert [c["id"] for c in result["legacy_children"]] == ["c1"]    # reported, never backfilled


def test_migrating_again_changes_nothing_and_keeps_the_applied_policy(runtime):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 5)
    cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as s:
        s.async_policy_apply(dict(schema_version=1, revision=1, global_capacity=3), actor="t")
    before = _policy(runtime)
    assert cut.migrate(runtime, lister=quiet)["already"] is True      # a later update, same schema
    assert _policy(runtime) == before and before[0][1] == 3           # the initial check is not re-applied
    assert len(_backups(runtime)) == 1


def test_an_interrupted_reservations_migration_resumes_without_duplicates(runtime, monkeypatch):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 5)
    real = st.MIGRATIONS
    monkeypatch.setattr(st, "MIGRATIONS", real[:-1] + (real[-1] + "; THIS IS NOT SQL",))
    with pytest.raises(cut.CutoverRefused, match="could not be upgraded"):
        cut.migrate(runtime, lister=quiet)
    assert _schema(runtime)[0] == 5 and not (V6_TABLES[-1] in _schema(runtime)[1])   # nothing half applied
    assert _backups(runtime) == []
    monkeypatch.setattr(st, "MIGRATIONS", real)
    assert cut.migrate(runtime, lister=quiet)["already"] is True
    assert _policy(runtime) == INITIAL_POLICY and len(_backups(runtime)) == 1


def test_a_policy_other_than_the_initial_one_right_after_the_upgrade_is_refused(runtime, monkeypatch):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 5)
    real = st.MIGRATIONS
    monkeypatch.setattr(st, "MIGRATIONS", real[:5] + (real[5].replace("VALUES (1, 0, 1,", "VALUES (1, 0, 3,"),) + real[6:])
    with pytest.raises(cut.CutoverRefused, match="initial execution policy"):
        cut.migrate(runtime, lister=quiet)


@pytest.mark.parametrize("damage, message", [
    ("DELETE FROM async_policy", "execution policy has 0 rows"),
    ("UPDATE async_policy SET provider_capacity = 'not json'", "unreadable JSON"),
    ("UPDATE tasks SET status = 'active' WHERE id = 'p1'; "
     "INSERT INTO execution_reservations VALUES ('t', 'zz', 'w', '', 'exclusive', 0, 0, 'a', 'a', 'a', NULL, NULL, 'exec-test')",
     "do not belong to an active task"),
])
def test_the_records_of_the_migration_are_validated(runtime, damage, message):
    cut.migrate(runtime, lister=quiet)
    conn = sqlite3.connect(st.db_path(runtime))
    conn.execute("PRAGMA foreign_keys = OFF")
    for statement in damage.split("; "):
        conn.execute(statement)
    conn.commit()
    conn.close()
    with pytest.raises(cut.CutoverRefused, match=message):
        cut.migrate(runtime, lister=quiet)


def test_a_base_without_the_new_tables_is_refused_when_it_claims_the_new_version(runtime):
    cut.migrate(runtime, lister=quiet)
    conn = sqlite3.connect(st.db_path(runtime))
    conn.execute("DROP TABLE claim_waits")
    conn.commit()
    conn.close()
    with pytest.raises(cut.CutoverRefused, match="missing tables: claim_waits"):
        cut.migrate(runtime, lister=quiet)


@pytest.mark.parametrize("damage", ["future", "marker", "garbage"])
def test_a_future_schema_a_bad_marker_or_a_corrupt_base_is_refused_and_nothing_is_lost(runtime, damage):
    cut.migrate(runtime, lister=quiet)
    before = _counts(runtime)
    if damage == "future":
        conn = sqlite3.connect(st.db_path(runtime))
        conn.execute(f"PRAGMA user_version = {st.SCHEMA_VERSION + 1}")
        conn.commit()
        conn.close()
    elif damage == "marker":
        (runtime / cut.MARKER_NAME).write_text('{"stamp": "nope"}', encoding="utf-8")
    else:
        raw = st.db_path(runtime).read_bytes()
        st.db_path(runtime).write_bytes(raw[:100] + b"\x00" * 300 + raw[400:])
    with pytest.raises(cut.CutoverRefused):
        cut.migrate(runtime, lister=quiet)
    if damage != "garbage":
        assert _counts(runtime) == before
    assert not list(runtime.glob("state-backups/pre-migration/*")) or damage != "future"


def test_the_apply_runs_under_the_lock_after_the_check_and_a_backup(runtime):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 5)
    log = runtime / "events.jsonl"
    seen = {}

    def apply():
        seen["backups"] = [p.name for p in (runtime / "state-backups" / "pre-update").glob("*.sqlite")]
        seen["version"] = _schema(runtime)[0]
        with pytest.raises(st.StateBusy):                  # nobody else can claim in the meantime
            with st.session(runtime, timeout=0.2, auto_backup=False):
                pass
    result = cut.migrate(runtime, lister=quiet, apply=apply, events=log)
    assert seen["version"] == 5 and len(seen["backups"]) == 1 and "-v5-" in seen["backups"][0]
    assert _schema(runtime)[0] == st.SCHEMA_VERSION and result["pre_update_backup"].endswith(".sqlite")
    names = [json.loads(line)["event"] for line in log.read_text().splitlines()]
    assert names == ["cutover-lock", "quiet-verified", "backup", "apply-start", "apply-done",
                     "migrated-and-validated"]


def test_a_failed_apply_migrates_nothing(runtime):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 5)

    def apply():
        raise cut.CutoverRefused("the code could not be replaced")
    with pytest.raises(cut.CutoverRefused, match="could not be replaced"):
        cut.migrate(runtime, lister=quiet, apply=apply)
    assert _schema(runtime)[0] == 5                         # old schema, untouched
    assert len(list((runtime / "state-backups" / "pre-update").glob("*.sqlite"))) == 1


def test_the_apply_is_not_run_for_a_base_that_cannot_be_trusted(runtime):
    cut.migrate(runtime, lister=quiet)
    conn = sqlite3.connect(st.db_path(runtime))
    conn.execute(f"PRAGMA user_version = {st.SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()
    ran = []
    with pytest.raises(cut.CutoverRefused, match="newer than the target code"):
        cut.migrate(runtime, lister=quiet, apply=lambda: ran.append(1))
    assert ran == []


def test_the_apply_waits_for_quiet_first(runtime):
    cut.migrate(runtime, lister=quiet)
    ran = []
    with pytest.raises(cut.CutoverRefused, match="still running"):
        cut.migrate(runtime, wait=0.1, lister=lambda: [(4242, "python3 supervisor.py")],
                    apply=lambda: ran.append(1))
    assert ran == []


def test_the_files_branch_applies_after_its_copy_and_starts_at_capacity_one(runtime):
    log = runtime / "events.jsonl"
    order = []
    result = cut.migrate(runtime, lister=quiet, events=log,
                         apply=lambda: order.append(sorted(p.name for p in runtime.glob("pre-state-*"))))
    assert order and order[0], "the copy of the sources exists before the code is replaced"
    assert _policy(runtime) == INITIAL_POLICY and result["already"] is False
    assert [c["id"] for c in result["legacy_children"]] == ["c1", "c2"]
    again = cut.migrate(runtime, lister=quiet)
    assert again["already"] is True and again["caught_up"]["tasks"] == 0      # no reimport
    assert _counts(runtime)["tasks"] == 7


@pytest.mark.parametrize("step", ["after-copy", "after-import", "after-place", "after-format"])
def test_the_files_branch_killed_midway_finishes_with_one_policy_row(runtime, step):
    with pytest.raises(RuntimeError):
        cut.migrate(runtime, lister=quiet, _fail_at=step)
    cut.migrate(runtime, lister=quiet)
    assert _policy(runtime) == INITIAL_POLICY


@pytest.mark.parametrize("cmd", [
    "python3 /x/skills/solar-async-tasks/scripts/supervisor.py --runtime /r",
    "bash launch_supervisor.sh", "bash ./stop_supervisor.sh --drain", "python3 supervisor.py",
])
def test_a_resident_supervisor_is_seen_however_it_was_called(runtime, cmd):
    reasons = cut.in_flight(runtime, lambda: [(4242, cmd)])
    assert reasons and "Solar process still running" in reasons[0]


def test_the_cli_applies_through_a_hook_and_writes_the_events(runtime, tmp_path):
    cut.migrate(runtime, lister=quiet)
    _downgrade(runtime, 5)
    hook = tmp_path / "hook.sh"
    hook.write_text("#!/bin/sh\necho applied > '%s'\n" % (tmp_path / "applied"), encoding="utf-8")
    hook.chmod(0o755)
    events = tmp_path / "events.jsonl"
    done = subprocess.run([sys.executable, str(_SCRIPT), "--root", str(runtime), "migrate",
                           "--apply-hook", str(hook), "--events-file", str(events)],
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "applied").read_text() == "applied\n" and _schema(runtime)[0] == st.SCHEMA_VERSION
    assert "apply-done" in events.read_text()
    hook.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    _downgrade(runtime, 5)
    failed = subprocess.run([sys.executable, str(_SCRIPT), "--root", str(runtime), "migrate",
                             "--apply-hook", str(hook)], capture_output=True, text=True, timeout=60)
    assert failed.returncode == 2 and "apply hook failed (exit 3)" in failed.stderr
    assert _schema(runtime)[0] == 5


def test_processes_of_another_install_do_not_block_a_cutover(tmp_path, monkeypatch):
    mine, other = tmp_path / "mine", tmp_path / "other"
    table = tmp_path / "ps.txt"
    table.write_text(
        f"101 python3 {other}/core/skills/solar-async-tasks/scripts/supervisor.py run\n"
        f"102 bash {other}/core/skills/solar-async-tasks/scripts/execute_active.sh --task x --token y\n"
        f"103 python3 {mine}/core/skills/solar-async-tasks/scripts/supervisor.py run\n"
        f"104 bash ./run_worker.sh --diagnostic\n"
        f"105 vim notes.txt\n", encoding="utf-8")
    monkeypatch.setenv("SOLAR_CUTOVER_PS_OUTPUT_FILE", str(table))
    monkeypatch.setenv("SOLAR_CUTOVER_INSTALL_ROOTS", str(mine))
    assert [pid for pid, _ in cut.list_processes()] == [103, 104, 105]      # 104 names no install: it counts
    monkeypatch.setenv("SOLAR_CUTOVER_INSTALL_ROOTS", f"{mine}:{other}")      # the update names the live install
    assert [pid for pid, _ in cut.list_processes()] == [101, 102, 103, 104, 105]
    reasons = cut.in_flight(tmp_path, cut.list_processes)
    assert any("pid 101" in r for r in reasons) and not any("pid 105" in r for r in reasons)


def test_a_snapshot_install_under_the_workspace_still_counts(tmp_path, monkeypatch):
    workspace, other = tmp_path / "ws", tmp_path / "other"
    table = tmp_path / "ps.txt"
    table.write_text(
        f"201 python3 {workspace}/.agents/skills/solar-async-tasks/scripts/supervisor.py run\n"
        f"202 python3 {other}/.agents/skills/solar-async-tasks/scripts/supervisor.py run\n", encoding="utf-8")
    monkeypatch.setenv("SOLAR_CUTOVER_PS_OUTPUT_FILE", str(table))
    monkeypatch.setenv("SOLAR_CUTOVER_INSTALL_ROOTS", str(tmp_path / "live"))
    monkeypatch.delenv("SOLAR_WORKSPACE", raising=False)
    assert cut.list_processes() == []                           # neither names the live install
    monkeypatch.setenv("SOLAR_WORKSPACE", str(workspace))        # the workspace's own snapshot skills count
    assert [pid for pid, _ in cut.list_processes()] == [201]


def test_v6_to_v7_keeps_an_already_applied_noninitial_policy(runtime):
    cut.migrate(runtime, lister=quiet)
    _base_at(runtime, 6)
    with sqlite3.connect(st.db_path(runtime)) as conn:
        conn.execute("UPDATE async_policy SET revision = 4, global_capacity = 3")
    before = _policy(runtime)
    assert cut.migrate(runtime, lister=quiet)["already"] is True
    assert _schema(runtime)[0] == st.SCHEMA_VERSION and _policy(runtime) == before


@pytest.mark.parametrize("kind", ["ending", "hold"])
def test_rollback_refuses_unreleased_cleanup_even_when_no_task_is_active(runtime, monkeypatch, kind):
    cut.migrate(runtime, lister=quiet)
    with st.session(runtime, auto_backup=False) as store:
        if kind == "hold":
            st.cleanup_holds_write(runtime, [dict(task_id="ghost", access_class="exclusive")])
        else:
            from dead_process import dead_pid
            task = store.task_create([("title", '"Finishing"')], "\n# Finishing\n", status="queued")
            token = store.task_claim_detail(task, "test")["token"]
            store.reservation_attach(task, token, pid=dead_pid())
            store.task_complete(task, token=token)
            assert store.task_status(task) == "completed"
    before = _snapshot(runtime)
    with pytest.raises(cut.CutoverRefused, match="cleanup holds remain"):
        cut.rollback(runtime, lister=quiet)
    assert st.read_format(runtime) == st.FORMAT_SQLITE
    assert _snapshot(runtime) == before


def _legacy(status, pending, executable=False):
    return dict(id=f"c-{status}", parent_id="p", status=status, approval="valid", executable=executable, pending=pending)


def test_the_update_note_ignores_historical_legacy_children():
    """#79: 15 completed children without provenance are history, not a request to approve again."""
    history = [dict(_legacy("completed", False), id=f"c{i}") for i in range(15)]
    assert cut._legacy_note({"legacy_children": history}) is None
    assert cut._legacy_note({"legacy_children": [_legacy("cancelled", False), _legacy("error", False),
                                                 _legacy("archived", False), _legacy("draft", False)]}) is None


def test_the_update_note_counts_only_pending_children_when_history_is_mixed():
    mixed = [_legacy("completed", False), _legacy("completed", False), _legacy("queued", True)]
    note = cut._legacy_note({"legacy_children": mixed})
    assert note.startswith("Legacy subtasks without a derived authorization: 1 (1 not executable")
    assert "Nothing was backfilled" in note
