"""Recovery identity regressions: advance the clock, never signal real processes."""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from supervisor_support import CORE_ROOT  # puts the skill scripts on sys.path
import supervisor as mod


@pytest.fixture
def recovery(rig, monkeypatch):
    clock = {"now": 1005.0}
    process = {"kind": "alive", "epoch": 1001.0, "members": [300]}
    stopped, failed = [], []
    monkeypatch.setattr(mod.time, "time", lambda: clock["now"])
    monkeypatch.setattr(mod.lib, "matches", lambda *args: ("gone", {}))
    monkeypatch.setattr(mod.lib, "probe", lambda pid: (process["kind"], {"epoch": process["epoch"]}))
    monkeypatch.setattr(mod, "group_members", lambda pgid: process["members"] if pgid == 300 else [])

    def stop(pgid, *args):
        stopped.append(pgid)
        process["members"] = []
        return True

    monkeypatch.setattr(mod, "stop_group", stop)

    @contextmanager
    def session():
        yield SimpleNamespace(task_get=lambda task: {"pid": 300})

    def build():
        sup = rig.build()
        monkeypatch.setattr(sup, "_session", session)
        monkeypatch.setattr(sup, "_lease_expired", lambda row: False)
        monkeypatch.setattr(sup, "_fail", lambda task, token, reason, detail: failed.append(reason))
        return sup

    row = dict(task_id="lost", token="fixture", owner_pid=200, owner_started="original")
    record = dict(task_id="lost", token="fixture", worker="old-supervisor", pid=200,
                  pgid=200, provider_pid=300, started="original", dispatched_epoch=1000.0, access={})
    return SimpleNamespace(build=build, row=row, record=record, clock=clock, process=process,
                           stopped=stopped, failed=failed)


@pytest.mark.parametrize("delay", [5, 60, 3600])
def test_delayed_recovery_uses_original_dispatch_time(recovery, delay):
    r = recovery
    r.clock["now"] = 1000.0 + delay
    sup = r.build()
    sup._examine(r.row, r.record, startup=True)
    assert r.stopped == [300]
    assert r.failed == ["executor_lost"]
    assert not sup.blocked


def test_blocked_evidence_survives_sweeps_disk_and_another_restart(recovery):
    r = recovery
    sup = r.build()
    r.process["members"] = None
    sup._examine(r.row, r.record, startup=True)
    for now in (1060.0, 1120.0):
        r.clock["now"] = now
        sup._examine(r.row, dict(sup.blocked["lost"]), startup=False)
        assert sup.blocked["lost"]["dispatched_epoch"] == 1000.0
        assert sup.blocked["lost"]["provider_pid"] == 300
    sup._save_records()
    again = r.build()
    again._load_blocked()
    record = dict(again.blocked["lost"])
    assert record["dispatched_epoch"] == 1000.0 and record["provider_pid"] == 300
    r.process["members"] = [300]
    again._examine(r.row, record, startup=True)
    assert r.stopped == [300] and r.failed == ["executor_lost"]


def test_adopted_execution_keeps_original_dispatch_time(recovery, monkeypatch):
    r = recovery
    monkeypatch.setattr(mod.lib, "matches", lambda *args: ("alive", {}))
    sup = r.build()
    sup._examine(r.row, r.record, startup=True)
    adopted = sup.children["lost"]
    assert adopted.dispatched_epoch == 1000.0
    assert sup._provider_group(adopted, immediate=False) == ("alive", 300)
    assert adopted.record()["dispatched_epoch"] == 1000.0


@pytest.mark.parametrize("evidence", [None, "1000", True, 0, -1, float("nan"), float("inf"), 10**400])
def test_invalid_dispatch_evidence_never_authorizes_a_signal(recovery, evidence):
    r = recovery
    r.clock["now"] = 1001.5
    r.record["dispatched_epoch"] = evidence
    sup = r.build()
    sup._examine(r.row, r.record, startup=True)
    assert r.stopped == [] and r.failed == []
    assert sup.blocked["lost"]["reason"] == "group_uncertain"
    assert sup.blocked["lost"]["dispatched_epoch"] is None


def test_clock_rollback_preserves_evidence_until_recovery_can_prove_ownership(recovery):
    r = recovery
    r.clock["now"] = 999.0
    sup = r.build()
    sup._examine(r.row, r.record, startup=True)
    assert sup.blocked["lost"]["dispatched_epoch"] == 1000.0
    assert r.stopped == [] and r.failed == []
    sup._save_records()  # startup rewrites children_file, so blocked must retain the evidence
    again = r.build()
    assert again._load_records() == {}
    again._load_blocked()
    record = dict(again.blocked["lost"])
    r.clock["now"] = 998.0
    again._examine(r.row, record, startup=True)
    assert again.blocked["lost"]["dispatched_epoch"] == 1000.0
    assert r.stopped == [] and r.failed == []
    r.clock["now"] = 1005.0
    again._examine(r.row, dict(again.blocked["lost"]), startup=False)
    assert r.stopped == [300] and r.failed == ["executor_lost"]


def test_finite_future_evidence_survives_even_when_it_cannot_be_displayed(recovery, monkeypatch):
    r = recovery
    r.record["dispatched_epoch"] = 1e308
    monkeypatch.setattr(mod.lib, "matches", lambda *args: ("alive", {}))
    sup = r.build()
    sup._examine(r.row, r.record, startup=True)
    adopted = sup.children["lost"]
    assert adopted.record()["dispatched_epoch"] == 1e308
    assert adopted.view()["since"] is None
    assert sup._provider_group(adopted) == ("uncertain", 300)


@pytest.mark.parametrize("kind", ["alive", "gone"])
@pytest.mark.parametrize("immediate", [False, True])
def test_future_dispatch_blocks_both_ownership_paths_until_clock_catches_up(recovery, kind, immediate):
    r = recovery
    r.process["kind"] = kind
    r.clock["now"] = 999.0
    sup = r.build()
    execution = mod.Execution("lost", "fixture", "worker")
    execution.dispatched_epoch = 1000.0
    assert sup._provider_group(execution, immediate=immediate) == ("uncertain", 300)
    assert not sup._settle_provider_group(execution, immediate=immediate)
    assert r.stopped == []
    r.clock["now"] = 1005.0
    expected = "alive" if kind == "alive" or immediate else "uncertain"
    assert sup._provider_group(execution, immediate=immediate) == (expected, 300)


@pytest.mark.parametrize("immediate", [False, True])
def test_adoption_without_dispatch_evidence_reports_unknown_time(recovery, monkeypatch, immediate):
    r = recovery
    del r.record["dispatched_epoch"]
    monkeypatch.setattr(mod.lib, "matches", lambda *args: ("alive", {}))
    sup = r.build()
    sup._examine(r.row, r.record, startup=True)
    adopted = sup.children["lost"]
    assert adopted.view()["since"] is None
    assert sup._provider_group(adopted, immediate=immediate) == ("uncertain", 300)
    assert r.stopped == []


@pytest.mark.parametrize("immediate", [False, True])
def test_a_live_leader_older_than_dispatch_is_never_proven_owned(recovery, immediate):
    r = recovery
    r.process["epoch"] = 900.0
    sup = r.build()
    execution = mod.Execution("lost", "fixture", "worker")
    execution.dispatched_epoch = 1000.0
    assert sup._provider_group(execution, immediate=immediate) == ("uncertain", 300)
    assert not sup._settle_provider_group(execution, immediate=immediate)
    assert r.stopped == []


@pytest.mark.parametrize("kind,epoch", [("alive", 900.0), ("gone", 1001.0), ("unknown", 1001.0)])
def test_foreign_or_unproven_provider_group_remains_blocked(recovery, kind, epoch):
    r = recovery
    r.process.update(kind=kind, epoch=epoch)
    sup = r.build()
    sup._examine(r.row, r.record, startup=True)
    assert r.stopped == [] and r.failed == []
    assert sup.blocked["lost"]["reason"] == "group_uncertain"


# ---------------------------------------------------------------------------
# Issue #233: a machine that slept, or a clock that was set, is not a lost lease
# ---------------------------------------------------------------------------

@pytest.fixture
def napping(rig, monkeypatch):
    clock = {"wall": 1_000_000.0, "mono": 500.0}
    monkeypatch.setattr(mod.time, "time", lambda: clock["wall"])
    monkeypatch.setattr(mod.time, "monotonic", lambda: clock["mono"])
    sup = rig.build()

    def passes(seconds, asleep=0.0):
        clock["wall"] += seconds + asleep
        clock["mono"] += seconds
        sup._note_clock()

    return SimpleNamespace(sup=sup, clock=clock, passes=passes,
                           lease=lambda at: dict(lease_expires_at=mod.lib.iso(at)))


def test_a_lease_gets_one_heartbeat_after_the_machine_wakes(napping):
    napping.passes(0.1)
    lease = napping.lease(napping.clock["wall"] + 290)
    napping.passes(0.1, asleep=3600)
    assert not napping.sup._lease_expired(lease), "the executor had no chance to renew it"
    for _ in range(int(napping.sup.lease_grace) + 1):
        napping.passes(1.0)
    assert napping.sup._lease_expired(lease), "a lease nobody renewed after the grace still expires"


def test_a_sleep_in_the_middle_of_a_pass_is_seen_too(napping):
    napping.passes(0.1)
    lease = napping.lease(napping.clock["wall"] + 290)
    napping.clock["wall"] += 3600                         # after the loop looked at the clock
    assert not napping.sup._lease_expired(lease)


def test_without_a_jump_a_lease_expires_at_once(napping):
    napping.passes(0.1)
    lease = napping.lease(napping.clock["wall"] + 2)
    for _ in range(4):
        napping.passes(1.0)
    assert napping.sup._lease_expired(lease)


def test_a_slow_pass_is_not_a_clock_jump(napping):
    napping.passes(0.1)
    lease = napping.lease(napping.clock["wall"] + 2)
    napping.passes(60.0)                                  # a hook that hung: the machine never slept
    assert napping.sup._lease_expired(lease)


def test_a_database_error_does_not_end_the_supervisor(rig):
    def broken():
        raise mod.sqlite3.OperationalError("database or disk is full")
    sup = rig.build()
    sup._guarded(broken)
    assert sup.state_errors == 1


def test_a_stop_that_could_not_read_the_state_is_tried_again(recovery, monkeypatch):
    r = recovery
    sup = r.build()
    ex = mod.Execution("t", "tok", "w", pid=200, started="original")
    ex.dispatched_epoch = 1000.0
    sup.children["t"] = ex
    fail = [True]

    def task_get(task):
        if ex.forced and fail:                            # only the read made while stopping it
            fail.pop()
            raise mod.sqlite3.OperationalError("disk I/O error")
        return {"pid": 300}

    @contextmanager
    def session():
        yield SimpleNamespace(task_get=task_get, cancellation_ids=lambda: [],
                              reservations=lambda: [{"task_id": "t", "token": "tok"}])

    monkeypatch.setattr(sup, "_session", session)
    monkeypatch.setattr(sup, "_lease_expired", lambda row: True)
    sup._guarded(sup._enforce)
    assert not fail and r.stopped == []
    assert ex.reason is None, "nobody stopped it yet"
    sup._guarded(sup._enforce)
    assert r.stopped == [300] and ex.reason == "lease_expired"


def test_an_execution_adopted_at_start_gets_one_heartbeat(rig, monkeypatch):
    sup = rig.build()
    monkeypatch.setattr(sup, "acquire", lambda: True)
    monkeypatch.setattr(sup, "_recover_holds", lambda previous: None)
    monkeypatch.setattr(sup, "_sweep", lambda startup=False: sup.children.update(
        t=mod.Execution("t", "tok", "w", pid=200, started="original", adopted=True)))
    assert sup.start() == 0
    lease = {"lease_expires_at": mod.lib.iso(mod.time.time() - 60)}
    assert not sup._lease_expired(lease), "the machine may have slept before this supervisor existed"
    sup._grace_until = 0.0
    assert sup._lease_expired(lease)
