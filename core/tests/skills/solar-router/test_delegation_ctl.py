"""
Fail-closed tests for delegation_ctl.py (A3 mandates).

Every case runs against mandates and evidence created in a temporary directory
(`SOLAR_DELEGATIONS_DIR` / `SOLAR_DELEGATIONS_RUNTIME`). Live mandates under
`sun/delegations/` must never be touched: `activate` treats `shadow.jsonl` as
proof of real shadow execution, so a test writing there would forge the
prerequisite of the gate it is meant to verify.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import delegation_ctl

CTL = Path(delegation_ctl.__file__).resolve()

SHADOW_MANDATE = """
delegation:
  name: fixture-shadow
  owner: Fixture Owner
  mode: shadow
  objective: fixture mandate in shadow
  allowed_actions:
    - dry-run
    - validate
    - run
    - score
    - resolve
  systems:
    - fixture
  limits:
    frequency: every 4 hours
    volume: fixture
  stop_conditions:
    - mandate expired or revoked
  valid_from: "2026-01-01"
  expires_at: "2099-01-01"
  revoke_with: fixture
  evidence_log: fixture
""".lstrip()

ACTIVE_BAD_FREQ = """
delegation:
  name: fixture-bad-freq
  owner: Fixture Owner
  mode: active
  objective: fixture with unparseable frequency
  allowed_actions:
    - run
    - score
  systems:
    - fixture
  limits:
    frequency: on-demand or daily when scheduled
    max_items_per_day: 20
  stop_conditions:
    - repeated failures >= 3 consecutive runs
  valid_from: "2026-01-01"
  expires_at: "2099-01-01"
  revoke_with: fixture
  evidence_log: fixture
""".lstrip()

ACTIVE_MANDATE = """
delegation:
  name: fixture-active
  owner: Fixture Owner
  mode: active
  objective: fixture mandate with volume limits
  allowed_actions:
    - dry-run
    - run
    - score
  systems:
    - fixture
  limits:
    frequency: every 4 hours
    max_items_per_day: 20
  stop_conditions:
    - repeated failures >= 3 consecutive runs
  valid_from: "2026-01-01"
  expires_at: "2099-01-01"
  revoke_with: fixture
  evidence_log: fixture
""".lstrip()

EXPIRED_MANDATE = ACTIVE_MANDATE.replace("fixture-active", "fixture-expired").replace(
    'expires_at: "2099-01-01"', 'expires_at: "2026-01-02"'
)

INCOMPLETE_MANDATE = """
delegation:
  name: fixture-incomplete
  owner: Fixture Owner
  mode: active
  objective: missing limits/stop_conditions/expiry
  allowed_actions:
    - run
  systems:
    - fixture
  valid_from: "2026-01-01"
""".lstrip()


class DelegationCtlTestCase(unittest.TestCase):
    """Isolate mandate dir + evidence runtime for every test."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.del_dir = tmp / "delegations"
        self.runtime = tmp / "runtime"
        self.del_dir.mkdir()
        self.runtime.mkdir()
        (self.del_dir / "fixture-shadow.yaml").write_text(SHADOW_MANDATE, encoding="utf-8")
        (self.del_dir / "fixture-active.yaml").write_text(ACTIVE_MANDATE, encoding="utf-8")
        (self.del_dir / "fixture-expired.yaml").write_text(EXPIRED_MANDATE, encoding="utf-8")
        (self.del_dir / "fixture-incomplete.yaml").write_text(INCOMPLETE_MANDATE, encoding="utf-8")
        (self.del_dir / "fixture-bad-freq.yaml").write_text(ACTIVE_BAD_FREQ, encoding="utf-8")
        self._env = {
            "SOLAR_DELEGATIONS_DIR": str(self.del_dir),
            "SOLAR_RUNTIME_ROOT": str(self.runtime),
        }
        self._saved = {key: os.environ.get(key) for key in self._env}
        os.environ.update(self._env)
        import solar_state
        from runtime_owner import bound_env, claim_test_owner
        claim_test_owner(self.runtime, Path(os.environ["SOLAR_WORKSPACE"]), monkeypatch=bound_env(self))
        with solar_state.cutover(self.runtime) as cut:
            cut.upgrade_schema()
            cut.set_format("sqlite")
        self.addCleanup(self._restore)

    def _restore(self):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        env = {**os.environ, **self._env}
        return subprocess.run(
            [sys.executable, str(CTL), *args], env=env, text=True, capture_output=True
        )

    @staticmethod
    def payload(proc: subprocess.CompletedProcess) -> dict:
        return json.loads(proc.stdout or proc.stderr)

    def write_events(self, name: str, *records: dict) -> None:
        import solar_state
        with solar_state.session() as store:
            for record in records:
                store.delegation_event_append(name, "events", record)


class TestMandateChecks(DelegationCtlTestCase):
    def test_status_lists_mandates(self):
        proc = self.cli("status")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("fixture-shadow", proc.stdout)

    def test_shadow_forbids_mutating_action(self):
        proc = self.cli("check", "fixture-shadow", "--action", "run")
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(
            any("shadow mode forbids" in e for e in self.payload(proc)["errors"]),
            self.payload(proc),
        )

    def test_shadow_forbids_score_not_in_allowlist(self):
        proc = self.cli("check", "fixture-shadow", "--action", "score")
        self.assertNotEqual(proc.returncode, 0)
        errors = self.payload(proc)["errors"]
        self.assertTrue(any("shadow_safe_actions" in e for e in errors), errors)

    def test_shadow_forbids_resolve_writes(self):
        self.assertNotIn("resolve", delegation_ctl.DEFAULT_SHADOW_SAFE_ACTIONS)
        proc = self.cli("check", "fixture-shadow", "--action", "resolve")
        self.assertNotEqual(proc.returncode, 0)
        errors = self.payload(proc)["errors"]
        self.assertTrue(any("shadow_safe_actions" in e for e in errors), errors)

    def test_shadow_allows_non_mutating_action(self):
        proc = self.cli("check", "fixture-shadow", "--action", "dry-run")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self.payload(proc)["ok"])

    def test_action_outside_allowed_actions_is_refused(self):
        proc = self.cli("check", "fixture-shadow", "--action", "send")
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any("not in allowed_actions" in e for e in self.payload(proc)["errors"]))

    def test_expired_mandate_is_refused(self):
        proc = self.cli("check", "fixture-expired", "--action", "run")
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any("expired" in e for e in self.payload(proc)["errors"]))

    def test_incomplete_mandate_is_refused(self):
        errors = delegation_ctl.validate_mandate(self.del_dir / "fixture-incomplete.yaml")
        self.assertTrue(any("missing required" in e for e in errors), errors)

    def test_unknown_mandate_exits_one(self):
        self.assertEqual(self.cli("check", "does-not-exist").returncode, 1)


class TestActivation(DelegationCtlTestCase):
    def test_activate_requires_explicit_approval_flag(self):
        proc = self.cli("activate", "fixture-shadow")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--i-approve", proc.stderr)

    def test_activate_requires_shadow_evidence(self):
        proc = self.cli("activate", "fixture-shadow", "--i-approve")
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any("shadow evidence" in e for e in self.payload(proc)["errors"]))

    def test_activate_after_shadow_log_then_revoke_blocks_reactivation(self):
        logged = self.cli(
            "shadow-log", "fixture-shadow", "--action", "dry-run", "--details", "plan"
        )
        self.assertEqual(logged.returncode, 0, logged.stderr)
        self.assertFalse(json.loads(logged.stdout)["applied"])

        activated = self.cli("activate", "fixture-shadow", "--i-approve")
        self.assertEqual(activated.returncode, 0, activated.stderr)

        revoked = self.cli("revoke", "fixture-shadow")
        self.assertEqual(revoked.returncode, 0, revoked.stderr)

        proc = self.cli("activate", "fixture-shadow", "--i-approve")
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any("revoked" in e for e in self.payload(proc)["errors"]))

    def test_activate_rejects_forged_shadow_lines(self):
        import solar_state
        forged = [
            {"mode": "shadow", "applied": True, "intended_action": "dry-run"},
            {"mode": "active", "applied": False, "intended_action": "dry-run"},
            {"mode": "shadow", "applied": False, "intended_action": "send"},
        ]
        with solar_state.session() as store:
            for row in forged:
                store.delegation_event_append("fixture-shadow", "shadow", row)
        proc = self.cli("activate", "fixture-shadow", "--i-approve")
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any("valid shadow evidence" in e for e in self.payload(proc)["errors"]))

    def test_shadow_log_rejects_action_outside_allowed_actions(self):
        proc = self.cli(
            "shadow-log", "fixture-shadow", "--action", "send", "--details", "nope"
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any("not in allowed_actions" in e for e in self.payload(proc)["errors"]))

    def test_shadow_log_refuses_applied_flag_in_shadow_mode(self):
        proc = self.cli(
            "shadow-log",
            "fixture-shadow",
            "--action",
            "dry-run",
            "--details",
            "x",
            "--applied",
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(any("--applied" in e for e in self.payload(proc)["errors"]))


class TestRuntimeLimits(DelegationCtlTestCase):
    def mandate(self) -> Path:
        return self.del_dir / "fixture-active.yaml"

    def test_cadence_applies_only_to_automated_runs(self):
        recent = (datetime.now(timezone.utc) - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write_events(
            "fixture-active", {"ts": recent, "event": "execution_result", "result": "success"}
        )
        automated = delegation_ctl.validate_mandate(
            self.mandate(), for_execute=True, action="run", requested_items=1, automated=True
        )
        self.assertTrue(any("frequency limit" in e for e in automated), automated)

        interactive = delegation_ctl.validate_mandate(
            self.mandate(), for_execute=True, action="run", requested_items=1
        )
        self.assertEqual(interactive, [])

    def test_unparseable_frequency_fails_closed_when_automated(self):
        path = self.del_dir / "fixture-bad-freq.yaml"
        automated = delegation_ctl.validate_mandate(
            path, for_execute=True, action="run", requested_items=1, automated=True
        )
        self.assertTrue(any("frequency unparseable" in e for e in automated), automated)
        interactive = delegation_ctl.validate_mandate(
            path, for_execute=True, action="run", requested_items=1
        )
        self.assertEqual(interactive, [])

    def test_parse_frequency_days(self):
        self.assertEqual(delegation_ctl.parse_frequency_hours("every 24 hours"), 24)
        self.assertEqual(delegation_ctl.parse_frequency_hours("every 1 day"), 24)
        self.assertIsNone(delegation_ctl.parse_frequency_hours("on-demand or daily when scheduled"))

    def test_stop_conditions_apply_to_non_mutating_actions(self):
        failure = {"ts": "2026-01-01T00:00:00Z", "event": "execution_result", "result": "failure"}
        self.write_events("fixture-active", failure, failure, failure)
        errors = delegation_ctl.validate_mandate(
            self.mandate(), for_execute=True, action="score", requested_items=1
        )
        self.assertTrue(any("consecutive failures=3" in e for e in errors), errors)

    def test_consecutive_failures_stop_execution(self):
        failure = {"ts": "2026-01-01T00:00:00Z", "event": "execution_result", "result": "failure"}
        self.write_events("fixture-active", failure, failure, failure)
        errors = delegation_ctl.validate_mandate(
            self.mandate(), for_execute=True, action="run", requested_items=1
        )
        self.assertTrue(any("consecutive failures=3" in e for e in errors), errors)

    def test_stop_requested_blocks_execution(self):
        self.write_events("fixture-active", {"ts": "2026-01-01T00:00:00Z", "event": "stop_requested"})
        errors = delegation_ctl.validate_mandate(
            self.mandate(), for_execute=True, action="run", requested_items=1
        )
        self.assertTrue(any("stop requested" in e for e in errors), errors)

    def break_state(self, corrupt=True):
        """The runtime database is gone, or it is there and cannot be read."""
        import solar_state
        for path in self.runtime.rglob("*.sqlite*"):
            path.unlink()
        if corrupt:
            solar_state.db_path().write_bytes(b"not a database" * 200)

    def test_unreadable_state_is_not_an_absent_stop(self):
        self.write_events("fixture-active", {"ts": "2026-01-01T00:00:00Z", "event": "stop_requested"})
        self.break_state(corrupt=False)
        proc = self.cli("check", "fixture-active", "--action", "score", "--items", "1")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        payload = self.payload(proc)
        self.assertFalse(payload["ok"])
        self.assertTrue(any("state unavailable" in e for e in payload["errors"]), payload)

    def test_every_way_the_state_can_fail_refuses_execution(self):
        import sqlite3
        from unittest import mock
        import solar_state
        for error in (solar_state.StateUnavailable("gone"), solar_state.StateBusy("locked"),
                      sqlite3.OperationalError("disk I/O error"), OSError(5, "I/O error")):
            with self.subTest(error=str(error)), mock.patch.object(solar_state, "session", side_effect=error):
                errors = delegation_ctl.validate_mandate(
                    self.mandate(), for_execute=True, action="run", requested_items=1)
                self.assertTrue(any("state unavailable" in e for e in errors), errors)
                with self.assertRaises(type(error)):
                    delegation_ctl.runtime_events("fixture-active")

    def test_unreadable_state_refuses_a_reservation(self):
        self.break_state()
        proc = self.cli("record-usage", "fixture-active", "--action", "score", "--items", "1")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertTrue(any("state unavailable" in e for e in self.payload(proc)["errors"]))

    def test_state_lost_between_the_check_and_the_reservation_is_refused(self):
        import contextlib
        import io
        from unittest import mock
        import solar_state
        real, calls = solar_state.session, []

        def second_fails(*args, **kwargs):
            calls.append(1)
            if len(calls) > 1:
                raise solar_state.StateBusy("locked")
            return real(*args, **kwargs)

        err = io.StringIO()
        with mock.patch.object(solar_state, "session", side_effect=second_fails), contextlib.redirect_stderr(err):
            code = delegation_ctl.cmd_record_usage(
                SimpleNamespace(name="fixture-active", action="run", items=1, automated=False))
        self.assertEqual((code, len(calls)), (2, 2))
        self.assertIn("state unavailable", err.getvalue())

    def test_a_stop_applies_to_actions_named_status_or_check(self):
        import mandates
        for action in ("status", "check"):
            self.assertTrue(mandates.check_mandate("fixture-active", action)["ok"])
        self.write_events("fixture-active", {"ts": "2026-01-01T00:00:00Z", "event": "stop_requested"})
        for action in ("status", "check"):
            self.assertEqual(mandates.check_mandate("fixture-active", action)["errors"], ["runtime stop requested"])
            self.assertEqual(self.cli("check", "fixture-active", "--action", action).returncode, 2)
        self.assertEqual(self.cli("check", "fixture-active").returncode, 0, "a query of the file")
        self.break_state()
        for action in ("status", "check"):
            errors = mandates.check_mandate("fixture-active", action)["errors"]
            self.assertTrue(any("state unavailable" in e for e in errors), errors)

    def test_a_stop_that_arrives_before_the_reservation_is_obeyed(self):
        import contextlib
        import io
        from unittest import mock
        import mandates
        real = mandates.validate_mandate

        def then_stop(*args, **kwargs):
            errors = real(*args, **kwargs)
            self.write_events("fixture-active", {"ts": "2026-01-01T00:00:00Z", "event": "stop_requested"})
            return errors

        err = io.StringIO()
        with mock.patch.object(mandates, "validate_mandate", side_effect=then_stop), contextlib.redirect_stderr(err):
            code = delegation_ctl.cmd_record_usage(
                SimpleNamespace(name="fixture-active", action="run", items=1, automated=False))
        self.assertEqual(code, 2)
        self.assertIn("stop requested", err.getvalue())
        events = delegation_ctl.runtime_events("fixture-active")
        self.assertFalse([e for e in events if e["event"] == "usage_reserved"])

    def test_activation_needs_readable_stop_orders(self):
        import sqlite3
        from unittest import mock
        import mandates
        path = self.del_dir / "fixture-shadow.yaml"
        with mock.patch.object(mandates, "shadow_evidence_count", return_value=1):
            self.assertEqual(mandates.validate_mandate(path, for_activate=True), [])
            with mock.patch.object(mandates, "runtime_events", side_effect=sqlite3.DatabaseError("malformed")):
                errors = mandates.validate_mandate(path, for_activate=True)
        self.assertTrue(any("state unavailable" in e for e in errors), errors)

    def test_unreadable_state_refuses_activation_and_says_why(self):
        self.break_state()
        proc = self.cli("activate", "fixture-shadow", "--i-approve")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertTrue(any("state unavailable" in e for e in self.payload(proc)["errors"]))
        self.assertIn("mode: shadow", (self.del_dir / "fixture-shadow.yaml").read_text(encoding="utf-8"))

    def test_a_stop_order_blocks_activation_and_shows_in_status(self):
        self.assertEqual(self.cli("shadow-log", "fixture-shadow", "--action", "dry-run").returncode, 0)
        self.write_events("fixture-shadow", {"ts": "2026-01-01T00:00:00Z", "event": "stop_requested"})
        proc = self.cli("activate", "fixture-shadow", "--i-approve")
        self.assertEqual((proc.returncode, self.payload(proc)["errors"]), (2, ["runtime stop requested"]))
        self.assertIn("mode: shadow", (self.del_dir / "fixture-shadow.yaml").read_text(encoding="utf-8"))
        lines = self.cli("status").stdout.splitlines()
        self.assertTrue(any("fixture-shadow.yaml" in li and "health=stopped" in li for li in lines), lines)
        self.assertTrue(any("fixture-active.yaml" in li and "health=ok" in li for li in lines), lines)

    def activate_with(self, **patches):
        """`activate` after a valid shadow entry, with something that goes wrong past the validation."""
        import contextlib
        import io
        from unittest import mock
        import mandates
        self.assertEqual(self.cli("shadow-log", "fixture-shadow", "--action", "dry-run").returncode, 0)
        err = io.StringIO()
        with mock.patch.dict(vars(mandates), patches), contextlib.redirect_stderr(err):
            code = mandates.cmd_activate(SimpleNamespace(name="fixture-shadow", i_approve=True))
        self.assertEqual(code, 2)
        self.assertIn("mode: shadow", (self.del_dir / "fixture-shadow.yaml").read_text(encoding="utf-8"))
        return err.getvalue(), [e["event"] for e in mandates.runtime_events("fixture-shadow")]

    def test_a_stop_that_arrives_before_the_activation_is_obeyed(self):
        import mandates
        real = mandates.validate_mandate

        def then_stop(*args, **kwargs):
            errors = real(*args, **kwargs)
            self.write_events("fixture-shadow", {"ts": "2026-01-01T00:00:00Z", "event": "stop_requested"})
            return errors

        err, events = self.activate_with(validate_mandate=then_stop)
        self.assertIn("stop requested", err)
        self.assertEqual(events, ["stop_requested"])

    def test_activation_is_refused_when_its_event_cannot_be_recorded(self):
        from unittest import mock
        import solar_state
        with mock.patch.object(solar_state.Session, "delegation_decide_append",
                               side_effect=solar_state.StateBusy("locked")):
            err, events = self.activate_with()
        self.assertIn("could not be recorded", err)
        self.assertEqual(events, [])

    def test_an_activation_that_cannot_be_written_says_so(self):
        from unittest import mock
        import mandates
        mandate = self.del_dir / "fixture-shadow.yaml"
        with mock.patch.object(mandates.os, "replace", side_effect=OSError(28, "no space")):
            err, events = self.activate_with()
        self.assertIn("could not be recorded or written", err)
        self.assertEqual(events, [])
        mandate.chmod(0o400)                   # really read-only, not simulated
        err, events = self.activate_with()
        self.assertIn("read-only", err)
        self.assertEqual(events, [])
        self.assertIn("mode: shadow", mandate.read_text(encoding="utf-8"))
        self.assertEqual(list(self.del_dir.glob(".*.tmp")), [])

    def test_an_activation_whose_event_fails_does_not_touch_the_file(self):
        from unittest import mock
        import solar_state
        with mock.patch.object(solar_state, "_register_stream", side_effect=solar_state.StateBusy("locked")):
            err, events = self.activate_with()
        self.assertIn("could not be recorded", err)
        self.assertEqual(events, [])

    def test_a_revocation_does_not_wait_for_the_state(self):
        from unittest import mock
        import mandates
        import solar_state
        mandate = self.del_dir / "fixture-shadow.yaml"
        before = mandate.read_text(encoding="utf-8")
        self.assertIn("mode: shadow", before)
        seen = []

        def busy(*_args, **_kwargs):
            seen.append(mandate.read_text(encoding="utf-8"))
            mandate.write_text(before.replace("mode: shadow", "mode: active"), encoding="utf-8")
            raise solar_state.StateBusy("locked")

        with mock.patch.object(solar_state.Session, "delegation_decide_append", busy):
            self.assertEqual(mandates.cmd_revoke(SimpleNamespace(name="fixture-shadow")), 0)
        self.assertIn("mode: revoked", seen[0])
        self.assertIn("mode: revoked", mandate.read_text(encoding="utf-8"))

    def test_a_revocation_between_the_check_and_the_write_of_an_activation_wins(self):
        from unittest import mock
        import mandates
        real, mandate = mandates.stop_order_errors, self.del_dir / "fixture-shadow.yaml"
        calls = []

        def then_revoke(events):               # the last check of `activate`, inside the transaction
            calls.append(1)
            if len(calls) == 2:
                text = mandates.set_field(mandate.read_text(encoding="utf-8"), "mode", "revoked")
                mandates.write_mandate(mandate, mandates.set_field(text, "revoked_at", mandates.utc_now()))
            return real(events)

        self.assertEqual(self.cli("shadow-log", "fixture-shadow", "--action", "dry-run").returncode, 0)
        with mock.patch.object(mandates, "stop_order_errors", then_revoke):
            self.assertEqual(mandates.cmd_activate(SimpleNamespace(name="fixture-shadow", i_approve=True)), 2)
        self.assertEqual(len(calls), 2)
        self.assertIn("mode: revoked", mandate.read_text(encoding="utf-8"))
        self.assertEqual([e["event"] for e in mandates.runtime_events("fixture-shadow")], [])

    def test_activate_and_revoke_write_only_with_the_file_lock(self):
        import threading
        import mandates
        mandate = self.del_dir / "fixture-shadow.yaml"
        self.assertEqual(self.cli("shadow-log", "fixture-shadow", "--action", "dry-run").returncode, 0)
        files = sorted(self.del_dir.iterdir())
        for mode, command, args in (("active", mandates.cmd_activate, dict(i_approve=True)),
                                    ("revoked", mandates.cmd_revoke, {})):
            before = mandate.read_text(encoding="utf-8")
            thread = threading.Thread(target=command, args=(SimpleNamespace(name="fixture-shadow", **args),))
            with mandates.mandate_files_lock(required=True):
                thread.start()
                thread.join(0.7)
                self.assertTrue(thread.is_alive(), mode)
                self.assertEqual(mandate.read_text(encoding="utf-8"), before)
            thread.join(10)
            self.assertIn(f"mode: {mode}", mandate.read_text(encoding="utf-8"))
        self.assertEqual(sorted(self.del_dir.iterdir()), files, "the lock leaves nothing behind")

    def test_without_locks_only_a_revocation_goes_on(self):
        from unittest import mock
        import mandates
        no_locks = SimpleNamespace(LOCK_EX=2, flock=mock.Mock(side_effect=OSError(45, "not supported")))
        with mock.patch.object(mandates, "fcntl", no_locks):      # only here: the state has its own lock
            err, events = self.activate_with()
            self.assertIn("not supported", err)
            self.assertEqual(events, [])
            self.assertEqual(mandates.cmd_revoke(SimpleNamespace(name="fixture-shadow")), 0)
        self.assertIn("mode: revoked", (self.del_dir / "fixture-shadow.yaml").read_text(encoding="utf-8"))

    def test_a_second_write_that_fails_does_not_hide_the_revocation(self):
        import contextlib
        import io
        from unittest import mock
        import mandates
        import solar_state
        err, folder = io.StringIO(), self.del_dir

        def busy(*_args, **_kwargs):
            mandates.write_mandate = mock.Mock(side_effect=OSError(28, "no space"))
            raise solar_state.StateBusy("locked")

        with mock.patch.object(mandates, "write_mandate", mandates.write_mandate), \
                mock.patch.object(solar_state.Session, "delegation_decide_append", busy), \
                contextlib.redirect_stderr(err):
            self.assertEqual(mandates.cmd_revoke(SimpleNamespace(name="fixture-shadow")), 0)
        self.assertIn("check that it still is", err.getvalue())
        self.assertIn("mode: revoked", (folder / "fixture-shadow.yaml").read_text(encoding="utf-8"))

    @unittest.skipIf(os.geteuid() == 0, "root writes anywhere")
    def test_a_revocation_that_cannot_be_written_says_so(self):
        self.del_dir.chmod(0o500)
        self.addCleanup(self.del_dir.chmod, 0o700)
        proc = self.cli("revoke", "fixture-shadow")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("NOT revoked", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_an_event_that_is_not_an_object_stops_the_mandate(self):
        import sqlite3
        import solar_state
        self.write_events("fixture-active", {"ts": "2026-01-01T00:00:00Z", "event": "note"})
        with solar_state.session() as store:
            path = store.conn.execute("PRAGMA database_list").fetchone()[2]
        with sqlite3.connect(path) as conn:
            conn.execute("UPDATE delegation_events SET row = '[]'")
        conn.close()
        for command in (("check", "fixture-active", "--action", "run"), ("status",),
                        ("record-usage", "fixture-active", "--action", "run", "--items", "1")):
            proc = self.cli(*command)
            self.assertNotIn("Traceback", proc.stderr, command)
            self.assertIn("runtime state unavailable", proc.stdout + proc.stderr, command)

    def test_a_mandate_is_replaced_in_one_step(self):
        """A reader sees the old or the new text, never an empty file; link and mode stay."""
        from unittest import mock
        import mandates
        real = self.del_dir / "real.txt"
        real.write_text("mode: shadow\n", encoding="utf-8")
        real.chmod(0o640)
        link = self.del_dir / "linked.yaml"
        link.symlink_to(real)
        seen, replace = [], os.replace

        def watch(src, dst):
            seen.append(real.read_text(encoding="utf-8"))
            replace(src, dst)

        with mock.patch.object(mandates.os, "replace", watch):
            mandates.write_mandate(link, "mode: revoked")
        self.assertEqual(seen, ["mode: shadow\n"])
        self.assertEqual(real.read_text(encoding="utf-8"), "mode: revoked\n")
        self.assertTrue(link.is_symlink())
        self.assertEqual(real.stat().st_mode & 0o777, 0o640)
        self.assertEqual(list(self.del_dir.glob(".*.tmp")), [])

    def test_a_revocation_during_the_activation_is_not_lost(self):
        """Before the activation takes the state, and while it holds it."""
        import mandates
        import solar_state
        from unittest import mock
        name = SimpleNamespace(name="fixture-shadow")
        real = mandates.validate_mandate

        def then_revoke(*args, **kwargs):
            errors = real(*args, **kwargs)
            mandates.cmd_revoke(name)
            return errors

        self.assertEqual(self.cli("shadow-log", "fixture-shadow", "--action", "dry-run").returncode, 0)
        path = self.del_dir / "fixture-shadow.yaml"
        before = path.read_text(encoding="utf-8")
        with mock.patch.object(mandates, "validate_mandate", side_effect=then_revoke):
            self.assertEqual(mandates.cmd_activate(SimpleNamespace(name="fixture-shadow", i_approve=True)), 2)
        self.assertIn("mode: revoked", path.read_text(encoding="utf-8"))

        path.write_text(before, encoding="utf-8")
        write, started = mandates.write_mandate, []

        def revoke_meanwhile(target, text):
            if not started:
                started.append(subprocess.Popen(
                    [sys.executable, str(CTL), "revoke", "fixture-shadow"], env={**os.environ, **self._env},
                    stdout=subprocess.DEVNULL))
                with self.assertRaises(subprocess.TimeoutExpired):
                    started[0].wait(timeout=1.5)               # it waits for the activation to end
            write(target, text)

        with mock.patch.object(mandates, "write_mandate", side_effect=revoke_meanwhile):
            mandates.cmd_activate(SimpleNamespace(name="fixture-shadow", i_approve=True))
        self.assertEqual(started[0].wait(timeout=30), 0)
        self.assertIn("mode: revoked", path.read_text(encoding="utf-8"))

    def test_an_empty_action_is_not_a_query(self):
        proc = self.cli("check", "fixture-active", "--action", "")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(self.payload(proc)["query_only"])
        self.assertTrue(self.payload(self.cli("check", "fixture-active"))["query_only"])

    def test_results_and_revocation_with_unreadable_state(self):
        self.break_state()
        self.assertIn("health=unknown", self.cli("status").stdout)
        proc = self.cli("shadow-log", "fixture-shadow", "--action", "dry-run")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertTrue(any("nothing was recorded" in e for e in self.payload(proc)["errors"]))
        proc = self.cli("record-result", "fixture-active", "--result", "failure", "--exit-code", "1")
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertTrue(any("was not recorded" in e for e in self.payload(proc)["errors"]))
        proc = self.cli("revoke", "fixture-active")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("event was not recorded", proc.stderr)
        self.assertIn("mode: revoked", (self.del_dir / "fixture-active.yaml").read_text(encoding="utf-8"))

    def test_daily_volume_rejects_batch_crossing_limit(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
        self.write_events(
            "fixture-active",
            {"ts": today, "event": "usage_reserved", "items": 8},
            {"ts": today, "event": "usage_reserved", "items": 10},
        )
        errors = delegation_ctl.validate_mandate(
            self.mandate(), for_execute=True, action="run", requested_items=3
        )
        self.assertTrue(any("used=18 requested=3 max=20" in e for e in errors), errors)
        self.assertEqual(
            delegation_ctl.validate_mandate(
                self.mandate(), for_execute=True, action="run", requested_items=2
            ),
            [],
        )

    def test_volume_limited_mandate_requires_items(self):
        errors = delegation_ctl.validate_mandate(
            self.mandate(), for_execute=True, action="run"
        )
        self.assertTrue(any("requires --items" in e for e in errors), errors)

    def test_record_usage_reserves_under_lock_then_refuses(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
        self.write_events(
            "fixture-active",
            {"ts": today, "event": "usage_reserved", "items": 18},
        )
        args = SimpleNamespace(name="fixture-active", action="run", items=2, automated=False)
        self.assertEqual(delegation_ctl.cmd_record_usage(args), 0)
        self.assertEqual(
            delegation_ctl.daily_usage(delegation_ctl.runtime_events("fixture-active")), 20
        )
        self.assertEqual(
            delegation_ctl.cmd_record_usage(SimpleNamespace(**{**vars(args), "items": 1})), 2
        )


class TestLiveEvidenceIsUntouched(unittest.TestCase):
    def test_tests_never_write_into_live_shadow_logs(self):
        live = delegation_ctl.WORKSPACE / "sun" / "runtime" / "delegations"
        if not live.exists():
            self.skipTest("no live delegations runtime in this workspace")
        for shadow in live.glob("*/shadow.jsonl"):
            self.assertNotIn(
                "fixture", shadow.read_text(encoding="utf-8"), f"test evidence leaked: {shadow}"
            )


if __name__ == "__main__":
    unittest.main()
