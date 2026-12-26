"""Issue #233: a bad task or a failed daily copy must not stop the queue."""
import json
import logging
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

import solar_state
from solar_state import session

NOON = datetime(2026, 9, 25, 12, 0)
SCRIPTS = Path(solar_state.__file__).resolve().parents[2] / "solar-async-tasks" / "scripts"


def _store_raw(store, task_id, key, value):
    """What an older version could have saved, past today's checks."""
    pairs = json.loads(store.conn.execute("SELECT frontmatter FROM tasks WHERE id = ?", (task_id,)).fetchone()[0])
    pairs = [p for p in pairs if p[0] != key] + [[key, f" {value}"]]
    store.conn.execute("UPDATE tasks SET frontmatter = ? WHERE id = ?", (json.dumps(pairs), task_id))


@pytest.mark.parametrize("bad", ["24:00", "25:10", "12:60", "-1:00", "noon", "9"])
def test_an_invalid_time_is_refused_when_it_is_saved(ready, bad):
    with session(ready, auto_backup=False) as s:
        with pytest.raises(solar_state.FormatError):
            s.task_create([("title", '"t"'), ("scheduled_time", json.dumps(bad))])
        task = s.task_create([("title", '"t"')])
        with pytest.raises(solar_state.FormatError):
            s.task_set(task, "scheduled_time", bad)
        with pytest.raises(solar_state.FormatError):
            s.task_update(task, expected_row_version=s.task_get(task)["row_version"],
                          allowed_status=["draft"], fields={"scheduled_time": json.dumps(bad)})
        assert s.task_field(task, "scheduled_time") is None


@pytest.mark.parametrize("good", ["", "now", '"now"', "00:00", '"23:59"', "9:00"])
def test_valid_times_are_still_saved(ready, good):
    with session(ready, auto_backup=False) as s:
        task = s.task_create([("title", '"t"')])
        s.task_set(task, "scheduled_time", good)


def test_schedule_sh_fails_on_an_invalid_time(ready):
    with session(ready, auto_backup=False) as s:
        task = s.task_create([("title", '"t"')])
    done = subprocess.run(["bash", str(SCRIPTS / "schedule.sh"), task, "24:00"], capture_output=True, text=True)
    assert done.returncode != 0 and "Schedule updated" not in done.stdout and "24:00" in done.stderr
    done = subprocess.run(["bash", str(SCRIPTS / "schedule.sh"), task, "12:00"], capture_output=True, text=True)
    assert done.returncode == 0 and "Schedule updated" in done.stdout, done.stderr


def test_a_stored_invalid_time_does_not_stop_the_queue(ready):
    with session(ready, auto_backup=False) as s:
        s.task_create([("title", '"bad"'), ("priority", "high")], status="queued", task_id="bad")
        s.task_create([("title", '"good"'), ("priority", "low")], status="queued", task_id="good")
        _store_raw(s, "bad", "scheduled_time", '"24:00"')
        assert s.task_claim_next("w", now=NOON)["id"] == "good"
        assert s.task_status("bad") == "queued"
        assert {w["id"]: w["reason"] for w in s.queue_waits(now=NOON)}["bad"] == "schedule_invalid"


def test_a_task_that_cannot_be_read_does_not_stop_the_queue(ready, monkeypatch, caplog):
    real = solar_state._task_eligibility

    def broken(conn, row, *args, **kwargs):
        if row["id"] == "bad":
            raise ValueError("stored value")
        return real(conn, row, *args, **kwargs)

    monkeypatch.setattr(solar_state, "_task_eligibility", broken)
    with session(ready, auto_backup=False) as s:
        s.task_create([("title", '"bad"'), ("priority", "high")], status="queued", task_id="bad")
        s.task_create([("title", '"good"')], status="queued", task_id="good")
        with caplog.at_level(logging.WARNING, "solar_state"):
            assert s.task_claim_next("w", now=NOON)["id"] == "good"
            s.task_claim_next("w", now=NOON)
    assert sum("task_unreadable" in r.getMessage() for r in caplog.records) == 1       # not on every pass


@pytest.mark.parametrize("error", [OSError(28, "No space left on device"),
                                   sqlite3.OperationalError("database or disk is full")])
def test_a_failed_daily_copy_warns_and_the_session_continues(ready, monkeypatch, caplog, error):
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise error

    monkeypatch.setattr(solar_state, "_backup_retry_at", {})
    monkeypatch.setattr(solar_state, "backup_if_due", fail)
    with caplog.at_level(logging.WARNING, "solar_state"):
        for n in range(3):
            with session(ready) as s:
                s.task_create([("title", '"t"')], task_id=f"t{n}")
    assert len(calls) == 1, "a failing copy is not repeated in every session"
    assert sum("daily_backup_failed" in r.getMessage() for r in caplog.records) == 1
    monkeypatch.setattr(solar_state, "_backup_retry_at", {str(ready): 0.0})
    with session(ready):
        pass
    assert len(calls) == 2


def test_a_backup_folder_that_cannot_be_written_does_not_fail_the_session(ready, monkeypatch):
    monkeypatch.setattr(solar_state, "_backup_retry_at", {})
    folder = solar_state.backup_dir(ready, "daily")
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.write_text("a file where the folder should be")
    with session(ready) as s:
        assert s.task_create([("title", '"t"')])


def test_a_failed_copy_leaves_no_partial_file(ready, monkeypatch):
    with session(ready, auto_backup=False) as s:
        monkeypatch.setattr(solar_state.os, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
        with pytest.raises(OSError):
            solar_state.backup_now(s.conn, ready, "daily")
    assert not list(solar_state.backup_dir(ready, "daily").glob(".*partial*"))


def test_a_failed_copy_makes_the_other_processes_wait_too(ready, monkeypatch):
    calls = []
    real = solar_state.backup_now
    monkeypatch.setattr(solar_state, "backup_now", lambda *a: calls.append(1) or (_ for _ in ()).throw(OSError(28, "full")))
    lock = solar_state.backup_dir(ready, "daily") / ".lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.touch()
    solar_state.os.utime(lock, (0, 0))                                # left by yesterday's copy
    for _ in range(3):
        monkeypatch.setattr(solar_state, "_backup_retry_at", {})      # a new process remembers nothing
        with session(ready):
            pass
    assert len(calls) == 1
    old = lock.stat().st_mtime - solar_state.BACKUP_RETRY_SEC - 1
    solar_state.os.utime(lock, (old, old))
    monkeypatch.setattr(solar_state, "backup_now", real)
    with session(ready):
        pass
    assert len(list(lock.parent.glob("state-*.sqlite"))) == 1


@pytest.mark.parametrize("damaged", ["{oops", "[[]]", "{}", "null", '[["provider", 5]]',
                                     '[["title", "\\ud800"]]'])
@pytest.mark.parametrize("cancelled", [False, True])
def test_damaged_task_data_does_not_stop_the_queue(ready, damaged, cancelled):
    with session(ready, auto_backup=False) as s:
        s.task_create([("title", '"bad"'), ("priority", "high")], status="queued", task_id="bad")
        s.task_create([("title", '"good"')], status="queued", task_id="good")
        s.conn.execute("UPDATE tasks SET frontmatter = ? WHERE id = 'bad'", (damaged,))
        if cancelled:
            s.conn.execute("INSERT INTO cancellation_requests (task_id, requested_at) "
                           "VALUES ('bad', '2020-01-01T00:00:00Z')")
        s.conn.execute("INSERT INTO claim_waits (task_id, first_blocked_at, reason) "
                       "VALUES ('bad', '2020-01-01T00:00:00Z', 'exclusive_needs_idle')")
        assert {w["id"]: w["reason"] for w in s.queue_waits(now=NOON)}["bad"] == "task_unreadable"
        assert s.task_claim_detail("bad", "w", now=NOON)["reason"] == "task_unreadable"
        assert s.task_claim_next("w", now=NOON)["id"] == "good"
        assert s.task_status("bad") == "queued"
