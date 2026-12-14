"""Issue #209: one task prepared with a versioned human-decision wait (state layer).

Everything runs on a disposable runtime and workspace fixture. No model, form or provider runs here:
the native confirmation is a transport concern tested with the MCP server in solar-mcp.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import solar_state
from solar_state import ContinuationError, ContinuationInvariantBroken

PROPOSAL = "a" * 64
LEGACY_GOLDEN = "v2:4d9e9fa675fb8edf162b4ed10a8ab1f98e6ab67ad29f9a8db9183139822dcee0"


@pytest.fixture
def workspace(ready):
    root = Path(os.environ["SOLAR_WORKSPACE"])
    (root / "planets" / "solar").mkdir(parents=True)
    (root / "planets" / "other").mkdir(parents=True)
    return root


@pytest.fixture
def store(ready, workspace):
    with solar_state.session(ready, auto_backup=False) as opened:
        yield opened


def prepare(store, **over):
    args = dict(planet="solar", work_ref="work-1", step_id="step-1", title="Send the report",
                instructions="Write the weekly report.",
                fields=dict(object='"report"', scope='"workspace"', effect='"one file"',
                            planet='"solar"', priority="normal"),
                proposal_ref="proposal-1", proposal_digest=PROPOSAL, actor="test")
    args.update(over)
    return store.continuation_prepare(**args)



def tamper(store, task_id, key, value):
    with solar_state._transaction(store.conn) as conn:
        task = store.task_get(task_id)
        pairs = task["frontmatter"]
        solar_state._set_pair(pairs, key, " " + value)
        solar_state._write_task(conn, task_id, task["status"], pairs, task["body"], insert=False)


def drop_policy(store, task_id):
    """What a legacy or tampered row looks like: the field is gone but the row remains. The public
    API refuses to do this (see the immutability tests)."""
    with solar_state._transaction(store.conn) as conn:
        task = store.task_get(task_id)
        pairs = task["frontmatter"]
        solar_state._drop_pair(pairs, "continuation_policy")
        solar_state._write_task(conn, task_id, task["status"], pairs, task["body"], insert=False)


def decision(store, task_id, outcome="approve", key="decision-1", **over):
    seen = store.continuation_view(task_id)
    args = dict(task_id=task_id, outcome=outcome, request_key=key,
                proposal_digest=seen["proposal_digest"], task_fingerprint=seen["task_fingerprint"],
                expected_revision=seen["revision"])
    args.update(over)
    return args


def resolve(store, task_id, outcome="approve", key="decision-1", **over):
    return store.continuation_resolve(decision(store, task_id, outcome, key, **over), actor="test")


def counts(store):
    return tuple(store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                 for table in ("tasks", "continuations", "task_events", "continuation_receipts"))


def approved(store, **over):
    """A prepared, approved and queued task."""
    made = prepare(store, **over)
    resolve(store, made["task_id"])
    store.task_approve(made["task_id"], expected_row_version=store.task_get(made["task_id"])["row_version"])
    return made


# -- 1, 2, 3: atomic preparation, identity -------------------------------------------------------

@pytest.mark.parametrize("point", ["after_task", "after_binding", "after_audit"])
def test_a_failure_inside_preparation_leaves_no_partial_pair(store, monkeypatch, point):
    def boom(name):
        if name == point:
            raise RuntimeError("injected")
    monkeypatch.setattr(solar_state, "_continuation_fault", boom)
    audit_before = store.conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]
    with pytest.raises(RuntimeError):
        prepare(store)
    assert counts(store) == (0, 0, 0, 0)
    assert store.conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0] == audit_before
    monkeypatch.setattr(solar_state, "_continuation_fault", None)
    assert prepare(store)["created"] is True                      # nothing was left behind to collide


def test_prepare_stores_one_draft_pair_and_never_queues(store):
    made = prepare(store)
    task = store.task_get(made["task_id"])
    assert task["status"] == "draft" and made["created"] is True and made["state"] == "waiting"
    assert counts(store) == (1, 1, 1, 0)
    assert solar_state.value_of(dict(task["frontmatter"])["continuation_policy"]).count("proposal_digest") == 1
    policy = solar_state.parse_continuation_policy(solar_state.value_of(dict(task["frontmatter"])["continuation_policy"]))
    assert policy["continuation_id"] == made["continuation_id"] and "task_fingerprint" not in policy
    assert made["task_fingerprint"] == solar_state.material_digest(task["frontmatter"], task["body"])


def test_exact_retry_returns_the_same_ids_even_after_completion(store):
    first = approved(store)
    claimed = store.task_claim_detail(first["task_id"], "w")
    store.task_complete(first["task_id"], token=claimed["token"])
    again = prepare(store, actor="another-attempt")
    assert again["created"] is False
    assert (again["task_id"], again["continuation_id"]) == (first["task_id"], first["continuation_id"])
    assert again["task_status"] == "completed" and counts(store)[:2] == (1, 1)


def test_same_occurrence_with_other_content_is_a_conflict(store):
    prepare(store)
    with pytest.raises(ContinuationError) as caught:
        prepare(store, instructions="Something else entirely.")
    assert caught.value.code == "continuation_conflict"
    with pytest.raises(ContinuationError):
        prepare(store, proposal_digest="b" * 64)
    with pytest.raises(ContinuationError):
        prepare(store, claim_before="2099-01-01T00:00:00Z")
    assert counts(store)[:2] == (1, 1)
    assert prepare(store, step_id="step-2")["created"] is True      # a changed step needs a new step_id


def test_concurrent_prepares_with_the_same_occurrence_make_one_pair(ready, workspace):
    results, errors = [], []

    def attempt(n):
        try:
            with solar_state.session(ready, auto_backup=False) as opened:
                results.append(prepare(opened, actor=f"attempt-{n}"))
        except Exception as exc:                                    # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=attempt, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    assert len({(r["task_id"], r["continuation_id"]) for r in results}) == 1
    assert sum(r["created"] for r in results) == 1
    with solar_state.session(ready, auto_backup=False) as opened:
        assert counts(opened)[:2] == (1, 1)


def test_the_fingerprint_input_is_closed_and_ignores_generated_values(store):
    fields = dict(object='"report"', priority="normal", planet='"solar"')
    shape = solar_state.continuation_prep_input(fields, "T", "text\n", "ref", PROPOSAL, None, None)
    assert set(shape) == {"version", "task", "instructions", "proposal"}
    assert set(shape["proposal"]) == {"ref", "digest", "claim_before", "escalation_ref"}
    assert set(shape["task"]) == {"object", "priority", "title"}        # planet is identity, not content
    assert shape["instructions"] == "text"
    first = solar_state.continuation_prep_fingerprint(shape)
    assert first == solar_state.continuation_prep_fingerprint(
        solar_state.continuation_prep_input(dict(fields), "T", "text", "ref", PROPOSAL, None, None))
    for changed in (solar_state.continuation_prep_input(fields, "T", "text!", "ref", PROPOSAL, None, None),
                    solar_state.continuation_prep_input(dict(fields, object='"x"'), "T", "text", "ref", PROPOSAL, None, None),
                    solar_state.continuation_prep_input(fields, "T", "text", "ref2", PROPOSAL, None, None),
                    solar_state.continuation_prep_input(fields, "T", "text", "ref", PROPOSAL, "2099-01-01T00:00:00Z", None)):
        assert solar_state.continuation_prep_fingerprint(changed) != first


def test_volatile_values_do_not_change_the_retry_identity(store, monkeypatch):
    first = prepare(store)
    monkeypatch.setattr(solar_state, "_now", lambda: "2099-01-01T00:00:00Z")
    again = prepare(store, actor="later")
    assert again["created"] is False and again["prep_fingerprint"] == first["prep_fingerprint"]


def test_realpath_aliases_share_one_identity_and_other_planets_do_not(store, workspace):
    (workspace / "planets" / "alias").symlink_to(workspace / "planets" / "solar")
    first = prepare(store)
    via_alias = prepare(store, planet="alias",
                        fields=dict(object='"report"', scope='"workspace"', effect='"one file"',
                                    planet='"alias"', priority="normal"))
    assert via_alias["created"] is False and via_alias["task_id"] == first["task_id"]
    other = prepare(store, planet="other",
                    fields=dict(object='"report"', scope='"workspace"', effect='"one file"',
                                planet='"other"', priority="normal"))
    assert other["created"] is True and other["task_id"] != first["task_id"]
    with pytest.raises(ContinuationError) as caught:
        prepare(store, planet="missing", fields=dict(planet='"missing"'))
    assert caught.value.code == "continuation_planet_unknown"


def test_a_binding_never_serves_another_workspace_planet_or_work(store):
    first = prepare(store)
    second = prepare(store, work_ref="work-2")
    resolve(store, first["task_id"])
    assert store.continuation_view(second["task_id"])["condition"] == "waiting"
    with pytest.raises(ContinuationError) as caught:
        store.task_approve(second["task_id"])
    assert caught.value.code == "continuation_waiting"
    # A rebind that keeps the workspace id must not silently adopt earlier work.
    store.conn.execute("UPDATE continuations SET workspace_path = '/elsewhere' WHERE task_id = ?", (first["task_id"],))
    assert store.continuation_view(first["task_id"])["reason"] == "continuation_identity_mismatch"
    with pytest.raises(ContinuationError) as caught:
        prepare(store)
    assert caught.value.code == "continuation_identity_mismatch"
    store.conn.execute("UPDATE continuations SET workspace_path = ?, planet_path = '/not/the/planet' WHERE task_id = ?",
                       (store.conn.execute("SELECT workspace_path FROM continuations WHERE task_id = ?",
                                           (second["task_id"],)).fetchone()[0], first["task_id"]))
    assert store.continuation_view(first["task_id"])["reason"] == "continuation_identity_mismatch"


def test_only_ordinary_one_off_tasks_are_accepted(store):
    for field in ("recurring", "executor", "execution_profile", "subtask_policy", "state_home", "parent_task_id"):
        with pytest.raises(ContinuationError) as caught:
            prepare(store, fields=dict(planet='"solar"', **{field: '"x"'}))
        assert caught.value.code == "continuation_task_kind_unsupported"
    for bad in (dict(work_ref="has space"), dict(step_id="")):
        with pytest.raises(ContinuationError):
            prepare(store, **bad)
    for bad in ("2099-01-01T00:00:00", "tomorrow"):
        with pytest.raises(ContinuationError):
            prepare(store, claim_before=bad)
    assert counts(store) == (0, 0, 0, 0)


# -- 4, 5: the decision gates the existing queue path --------------------------------------------

def test_queue_approval_waits_for_an_approved_decision_and_never_runs_by_itself(store):
    made = prepare(store)
    task_id = made["task_id"]
    with pytest.raises(ContinuationError) as caught:
        store.task_approve(task_id)
    assert caught.value.code == "continuation_waiting" and store.task_status(task_id) == "draft"
    receipt = resolve(store, task_id)
    assert receipt["outcome"] == "approve" and store.task_status(task_id) == "draft"     # business approval alone
    assert store.task_claim_detail(task_id, "w") == dict(claimed=False, reason="not_queued")
    store.task_approve(task_id, expected_row_version=store.task_get(task_id)["row_version"])
    claimed = store.task_claim_detail(task_id, "supervisor")
    assert claimed["claimed"] and store.task_status(task_id) == "active"


def test_reject_leaves_a_readable_nonexecutable_draft(store):
    task_id = prepare(store)["task_id"]
    resolve(store, task_id, "reject")
    assert store.task_status(task_id) == "draft" and store.task_get(task_id) is not None
    for _ in range(2):
        with pytest.raises(ContinuationError) as caught:
            store.task_approve(task_id)
        assert caught.value.code == "continuation_rejected"
    view = store.continuation_view(task_id)
    assert view["condition"] == "rejected" and view["ready"] is False and view["next_owner"] == "planet"
    with pytest.raises(ContinuationError) as caught:
        resolve(store, task_id, "approve", key="decision-2")
    assert caught.value.code == "continuation_already_resolved"


def test_stale_or_wrong_arguments_record_no_decision(store):
    task_id = prepare(store)["task_id"]
    for over, code in ((dict(expected_revision=2), "continuation_revision_stale"),
                       (dict(proposal_digest="c" * 64), "continuation_proposal_mismatch"),
                       (dict(task_fingerprint="v2:" + "d" * 64), "continuation_fingerprint_mismatch")):
        with pytest.raises(ContinuationError) as caught:
            resolve(store, task_id, **over)
        assert caught.value.code == code
    assert store.continuation_view(task_id)["state"] == "waiting" and counts(store)[3] == 0


def test_an_edit_that_changes_the_task_invalidates_the_binding(store):
    task_id = prepare(store)["task_id"]
    store.task_update(task_id, expected_row_version=1, allowed_status=("draft",),
                      definition="\n# Send the report\n\nSomething else.\n")
    assert store.continuation_view(task_id)["reason"] == "continuation_fingerprint_diverged"
    with pytest.raises(ContinuationError) as caught:
        resolve(store, task_id)
    assert caught.value.code == "continuation_fingerprint_diverged"
    with pytest.raises(ContinuationError):
        store.task_approve(task_id)


# -- 6: receipts -----------------------------------------------------------------------------------

def test_the_receipt_is_read_back_without_any_gate_and_changes_nothing(store):
    task_id = prepare(store)["task_id"]
    receipt = resolve(store, task_id, key="lost-response")
    state_before = counts(store), store.task_get(task_id), store.conn.execute("SELECT * FROM continuations").fetchall()
    found = store.continuation_receipt(task_id, "lost-response")
    assert found["found"] and found["receipt"]["payload_fingerprint"] == receipt["payload_fingerprint"]
    assert found["receipt"]["outcome"] == "approve" and found["receipt"]["revision_after"] == 2
    assert (counts(store), store.task_get(task_id), store.conn.execute("SELECT * FROM continuations").fetchall()) == state_before
    other = store.continuation_receipt(task_id, "never-used")
    assert other["found"] is False and other["status"] == "unconfirmed" and other["resolved_with_other_key"] is True


def test_a_failure_before_the_resolution_commits_is_not_a_decision(store, monkeypatch):
    task_id = prepare(store)["task_id"]

    def boom(name):
        if name == "after_resolution":
            raise RuntimeError("injected after the grant was consumed")
    monkeypatch.setattr(solar_state, "_continuation_fault", boom)
    with pytest.raises(RuntimeError):
        resolve(store, task_id)
    monkeypatch.setattr(solar_state, "_continuation_fault", None)
    view = store.continuation_view(task_id)
    assert view["state"] == "waiting" and view["revision"] == 1 and counts(store)[3] == 0
    assert store.continuation_receipt(task_id, "decision-1")["status"] == "unconfirmed"
    with pytest.raises(ContinuationError):
        store.task_approve(task_id)
    assert resolve(store, task_id)["outcome"] == "approve"            # a fresh, explicit attempt works


def test_same_key_with_another_payload_conflicts_and_later_requests_are_refused(store):
    task_id = prepare(store)["task_id"]
    resolve(store, task_id, "approve", key="k")
    request = dict(task_id=task_id, request_key="k", outcome="reject",
                   proposal_digest=PROPOSAL, task_fingerprint=store.continuation_view(task_id)["task_fingerprint"],
                   expected_revision=1)
    with pytest.raises(ContinuationError) as caught:
        store.continuation_resolve(request)
    assert caught.value.code == "continuation_receipt_conflict"
    with pytest.raises(ContinuationError) as caught:
        store.continuation_resolve(dict(request, request_key="k2"))
    assert caught.value.code == "continuation_already_resolved"
    with pytest.raises(ContinuationError) as caught:
        store.continuation_resolution_preflight(decision(store, task_id, key="k", outcome="approve", expected_revision=1))
    assert caught.value.code == "continuation_already_resolved"        # the exact retry: point to the receipt
    with pytest.raises(ContinuationError) as caught:
        store.continuation_resolution_preflight(decision(store, task_id, key="k"))
    assert caught.value.code == "continuation_receipt_conflict"        # same key, another payload


# -- 7: both directions of the membership --------------------------------------------------------

def blocked(store, task_id, reason):
    with pytest.raises(ContinuationError) as caught:
        store.task_approve(task_id)
    assert caught.value.code == reason


def test_removing_the_policy_blocks_queue_and_claim_but_the_row_still_binds(store):
    made = approved(store)
    task_id = made["task_id"]
    store.task_return_to_draft(task_id, expected_row_version=store.task_get(task_id)["row_version"])
    drop_policy(store, task_id)
    assert store.continuation_member(task_id)
    blocked(store, task_id, "continuation_policy_removed")
    store.conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", (task_id,))
    assert store.task_claim_detail(task_id, "w") == dict(claimed=False, reason="continuation_policy_removed")
    assert store.task_claim_next_detail("w")["task"] is None


def test_a_policy_without_its_row_is_invalid_and_a_deleted_row_cannot_unbind(store):
    task_id = prepare(store)["task_id"]
    resolve(store, task_id)
    store.conn.execute("PRAGMA foreign_keys = OFF")
    store.conn.execute("DELETE FROM continuation_receipts")
    store.conn.execute("DELETE FROM continuations")
    blocked(store, task_id, "continuation_row_missing")
    assert store.continuation_member(task_id)
    assert store.continuation_view(task_id)["condition"] == "invalid"


def test_a_task_cannot_be_deleted_while_its_binding_exists(store):
    made = prepare(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.conn.execute("DELETE FROM tasks WHERE id = ?", (made["task_id"],))


@pytest.mark.parametrize("change", ["object", "kind", "policy-empty", "policy-null", "policy-other", "policy-swapped"])
def test_divergent_binding_blocks_queue_and_claim(store, change):
    first = prepare(store)
    other = prepare(store, work_ref="work-2")
    task_id = first["task_id"]
    resolve(store, task_id)
    if change == "object":
        store.task_set(task_id, "object", '"something else"')
        reason = "continuation_fingerprint_diverged"
    elif change == "kind":
        tamper(store, task_id, "recurring", "true")
        reason = "continuation_task_kind_changed"
    elif change in ("policy-empty", "policy-null"):
        tamper(store, task_id, "continuation_policy", "" if change == "policy-empty" else "null")
        reason = "continuation_policy_invalid"
    elif change == "policy-other":
        tamper(store, task_id, "continuation_policy", solar_state._canonical_json(dict(
            version=1, continuation_id=first["continuation_id"], proposal_ref="proposal-1", proposal_digest="b" * 64)))
        reason = "continuation_binding_diverged"
    else:
        tamper(store, task_id, "continuation_policy", store.task_field(other["task_id"], "continuation_policy"))
        reason = "continuation_binding_diverged"
    blocked(store, task_id, reason)
    store.conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", (task_id,))
    assert store.task_claim_detail(task_id, "w")["reason"] == reason
    assert store.task_claim_next_detail("w")["task"] is None


def test_an_empty_policy_is_invalid_not_undeclared():
    for raw in (None, "", "null", "  "):
        with pytest.raises(solar_state.FormatError):
            solar_state.parse_continuation_policy(raw)
    pairs = [["id", ' "t"'], ["continuation_policy", ""]]
    with pytest.raises(solar_state.FormatError):
        solar_state.validate_material(pairs)
    assert "continuation_policy" in solar_state.MATERIAL_KEYS
    assert "continuation_policy" not in solar_state.EMPTY_IS_UNDECLARED


def test_legacy_tasks_keep_their_digest_and_their_behavior(store):
    pairs = [["id", ' "t1"'], ["title", ' "T"'], ["object", ' "o"'], ["scope", ' "s"'], ["effect", ' "e"'],
             ["priority", " normal"], ["planet", ' "solar"']]
    assert solar_state.material_digest(pairs, "\n# T\n\nDo it\n") == LEGACY_GOLDEN
    task_id = store.task_create([("title", '"Plain"'), ("object", '"o"'), ("scope", '"s"'), ("effect", '"e"')],
                                "\n# Plain\n\nDo it\n")
    assert not store.continuation_member(task_id) and store.continuation_view(task_id) is None
    store.task_approve(task_id)
    claimed = store.task_claim_detail(task_id, "w")
    assert claimed["claimed"]
    assert store.task_adopt(task_id, "w2")["adopted"] is True


def test_unsupported_edits_are_refused_before_any_write(store):
    task_id = prepare(store)["task_id"]
    for fields in (dict(recurring="true"), dict(executor='"local"'), dict(continuation_policy="")):
        with pytest.raises(ContinuationError):
            store.task_update(task_id, expected_row_version=1, allowed_status=("draft",), fields=fields)
    assert store.task_get(task_id)["row_version"] == 1


def test_import_of_a_bound_document_cannot_be_claimed_without_its_row(store):
    task_id = prepare(store)["task_id"]
    document = store.task_export(task_id)
    other = document.replace(task_id, "imported-copy").replace("status: draft", "status: queued")
    with pytest.raises(ContinuationError) as caught:
        store.task_import(other, status="queued")
    assert caught.value.code == "continuation_row_missing"
    assert store.task_get("imported-copy") is None


# -- 8: claims -------------------------------------------------------------------------------------

def test_named_and_automatic_claims_enforce_the_same_guard(store):
    waiting = prepare(store)
    assert store.task_claim_detail(waiting["task_id"], "w")["reason"] == "not_queued"
    store.conn.execute("UPDATE tasks SET status = 'queued' WHERE id = ?", (waiting["task_id"],))
    assert store.task_claim_detail(waiting["task_id"], "w")["reason"] == "continuation_waiting"
    assert store.task_claim_next_detail("w")["task"] is None
    store.conn.execute("UPDATE tasks SET status = 'draft' WHERE id = ?", (waiting["task_id"],))
    good = approved(store, work_ref="work-3")
    claimed = store.task_claim_next_detail("w")
    assert claimed["task"]["id"] == good["task_id"]


def test_a_bound_task_cannot_become_active_through_a_plain_transition(store):
    made = approved(store)
    with pytest.raises(ContinuationError, match="use a claim"):
        store.task_transition(made["task_id"], "active")


def test_claim_before_is_read_from_a_fresh_clock_inside_the_transaction(store, monkeypatch):
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    made = approved(store, claim_before=deadline.isoformat())
    task_id = made["task_id"]
    reads = []

    def clock():
        reads.append(1)
        return deadline - timedelta(seconds=5) if len(reads) <= 1 else deadline + timedelta(seconds=1)
    monkeypatch.setattr(solar_state, "_continuation_now", clock)
    # The eligibility check passes (first read), the clock then crosses the deadline before consumption.
    result = store.task_claim_detail(task_id, "w")
    assert result == dict(claimed=False, reason="continuation_expired") and len(reads) >= 2
    row = store.conn.execute("SELECT first_claim_at FROM continuations").fetchone()
    assert row[0] is None and store.task_status(task_id) == "queued"
    assert store.task_claim_next_detail("w")["task"] is None
    assert store.continuation_view(task_id)["condition"] == "expired"


def test_a_queue_scan_that_crosses_the_deadline_after_the_lock_does_not_claim(store, monkeypatch):
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    approved(store, claim_before=deadline.isoformat(), work_ref="work-a")
    ready_one = approved(store, work_ref="work-b")                  # no deadline: still claimable
    reads = []

    def clock():
        reads.append(1)
        return deadline - timedelta(seconds=1) if len(reads) == 1 else deadline + timedelta(seconds=1)
    monkeypatch.setattr(solar_state, "_continuation_now", clock)
    claimed = store.task_claim_next_detail("w")
    assert claimed["task"]["id"] == ready_one["task_id"]            # the expired one was passed over
    assert store.conn.execute("SELECT COUNT(*) FROM continuations WHERE first_claim_at IS NOT NULL").fetchone()[0] == 1


def test_expiry_is_strict_and_applies_to_the_first_claim_only(store, monkeypatch):
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    made = approved(store, claim_before=deadline.isoformat())
    monkeypatch.setattr(solar_state, "_continuation_now", lambda: deadline)       # now == claim_before
    assert store.task_claim_detail(made["task_id"], "w")["reason"] == "continuation_expired"
    monkeypatch.setattr(solar_state, "_continuation_now", lambda: deadline - timedelta(microseconds=1))
    claimed = store.task_claim_detail(made["task_id"], "w")
    assert claimed["claimed"]
    monkeypatch.setattr(solar_state, "_continuation_now", lambda: deadline + timedelta(days=30))
    assert store.continuation_view(made["task_id"])["condition"] == "consumed"          # expiry invents no cancellation
    assert store.task_status(made["task_id"]) == "active"
    store.task_complete(made["task_id"], token=claimed["token"])


def test_concurrent_claims_resolve_and_cancel_leave_at_most_one_claim(ready, workspace):
    with solar_state.session(ready, auto_backup=False) as opened:
        made = approved(opened)
    claimed, errors = [], []

    def claimer(n):
        try:
            with solar_state.session(ready, auto_backup=False) as opened:
                result = opened.task_claim_detail(made["task_id"], f"w{n}")
                if result["claimed"]:
                    claimed.append(n)
        except Exception as exc:                                    # noqa: BLE001
            errors.append(exc)

    def canceller():
        try:
            with solar_state.session(ready, auto_backup=False) as opened:
                opened.task_cancel(made["task_id"])
        except Exception:                                           # noqa: BLE001
            pass

    threads = [threading.Thread(target=claimer, args=(n,)) for n in range(6)] + [threading.Thread(target=canceller)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors and len(claimed) <= 1
    with solar_state.session(ready, auto_backup=False) as opened:
        marked = opened.conn.execute("SELECT COUNT(*) FROM continuations WHERE first_claim_at IS NOT NULL").fetchone()[0]
        assert marked == len(claimed)


# -- 9: the use-once marker -------------------------------------------------------------------------

def test_the_marker_commits_with_the_claim_and_survives_release_requeue_and_replay(store):
    made = approved(store)
    task_id = made["task_id"]
    claimed = store.task_claim_detail(task_id, "w")
    assert claimed["claimed"]
    assert store.conn.execute("SELECT first_claim_at FROM continuations").fetchone()[0]
    store.task_release(task_id, "w", token=claimed["token"])
    assert store.task_status(task_id) == "queued"
    assert store.task_claim_detail(task_id, "w") == dict(claimed=False, reason="continuation_recovery_required")
    assert store.task_claim_next_detail("w")["task"] is None
    assert store.continuation_view(task_id)["condition"] == "recovery_required"
    with pytest.raises(ContinuationError) as caught:                 # a decision is never replayed through requeue
        resolve(store, task_id, key="again")
    assert caught.value.code == "continuation_already_resolved"
    assert store.continuation_receipt(task_id, "decision-1")["found"]        # receipts stay readable


def test_failure_then_requeue_does_not_admit_a_second_claim(store):
    made = approved(store)
    task_id = made["task_id"]
    claimed = store.task_claim_detail(task_id, "w")
    store.task_fail(task_id, "## Execution Error\n- error: provider failed\n", token=claimed["token"])
    with pytest.raises(ContinuationError) as caught:
        store.task_requeue(task_id)
    assert caught.value.code == "continuation_recovery_required"
    store.task_return_to_draft(task_id, expected_row_version=store.task_get(task_id)["row_version"])
    with pytest.raises(ContinuationError) as caught:                  # nothing frees the key or resets the marker
        store.task_approve(task_id)
    assert caught.value.code == "continuation_fingerprint_diverged"  # draft includes the retained failure history
    assert prepare(store)["created"] is False
    fresh = approved(store, step_id="step-2")                          # explicit recovery: a new step_id
    assert fresh["task_id"] != task_id


def test_a_consumed_or_expired_task_holds_no_capacity_and_starves_nothing(store):
    made = approved(store, work_ref="work-a")
    claimed = store.task_claim_detail(made["task_id"], "w")
    store.task_release(made["task_id"], "w", token=claimed["token"])
    independent = store.task_create([("title", '"Independent"'), ("object", '"o"'), ("scope", '"s"'), ("effect", '"e"')],
                                    "\n# Independent\n\nDo it\n", status="queued")
    assert store.conn.execute("SELECT COUNT(*) FROM execution_reservations").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM claim_waits").fetchone()[0] == 0
    assert store.task_claim_next_detail("w2")["task"]["id"] == independent


def test_adoption_of_the_same_admitted_execution_still_works_and_cannot_manufacture_one(store):
    made = approved(store)
    task_id = made["task_id"]
    claimed = store.task_claim_detail(task_id, "w")
    taken = store.task_adopt(task_id, "supervisor")
    assert taken["adopted"] is True and taken["token"] != claimed["token"]       # not bound to the old token
    snapshot = store.execution_snapshot(task_id, taken["token"])
    assert snapshot["digest"]
    store.conn.execute("UPDATE continuations SET first_claim_at = NULL")
    assert store.task_adopt(task_id, "other")["reason"] == "continuation_first_claim_missing"
    with pytest.raises(ContinuationInvariantBroken) as caught:
        store.execution_snapshot(task_id, taken["token"])
    assert not isinstance(caught.value, solar_state.ReviewInputsInvalid)
    assert caught.value.code == "continuation_first_claim_missing"


def test_an_imported_active_bound_task_is_neither_adopted_nor_executed(store):
    made = prepare(store)
    document = store.task_export(made["task_id"])
    imported = document.replace(made["task_id"], "imported-active").replace("status: draft", "status: active")
    with pytest.raises(ContinuationError) as caught:
        store.task_import(imported, status="active")
    assert caught.value.code == "continuation_row_missing"
    assert store.task_get("imported-active") is None
    assert store.conn.execute("SELECT COUNT(*) FROM execution_reservations").fetchone()[0] == 0
    # Simulate a pre-existing malformed import: even legacy active rows cannot be adopted.
    pairs, body = solar_state.parse_task_document(imported)
    with solar_state._transaction(store.conn) as conn:
        solar_state._write_task(conn, "imported-active", "active", pairs, body, insert=True)
    assert store.task_adopt("imported-active", "w")["reason"] == "continuation_row_missing"
    assert store.continuation_member("imported-active")


def test_continuation_failures_do_not_enter_review_input_recovery(store, monkeypatch):
    made = approved(store)
    task_id = made["task_id"]
    claimed = store.task_claim_detail(task_id, "w")
    called = []
    monkeypatch.setattr(solar_state.Session, "task_reprepare", lambda *a, **k: called.append(a))
    approval = {k: store.task_field(task_id, k) for k in solar_state.APPROVAL_KEYS}
    drop_policy(store, task_id)
    with pytest.raises(ContinuationInvariantBroken) as caught:
        store.execution_snapshot(task_id, claimed["token"])
    assert caught.value.code == "continuation_policy_removed" and not called
    assert {k: store.task_field(task_id, k) for k in solar_state.APPROVAL_KEYS} == approval


# -- 13: read surfaces ------------------------------------------------------------------------------

def test_read_surfaces_distinguish_every_condition_and_stay_passive(store):
    waiting = prepare(store, work_ref="w-wait", escalation_ref="inbox:item-7")
    view = store.continuation_view(waiting["task_id"])
    assert (view["condition"], view["reason"], view["next_owner"], view["ready"]) == (
        "waiting", "continuation_waiting", "human", False)
    assert view["escalation_ref"] == "inbox:item-7" and view["wait_age_seconds"] >= 0
    assert view["proposal_ref"] == "proposal-1" and view["task_fingerprint"] == waiting["task_fingerprint"]
    assert "passive" in view["attention"]
    resolve(store, waiting["task_id"])
    approved_view = store.continuation_view(waiting["task_id"])
    assert (approved_view["condition"], approved_view["next_owner"], approved_view["ready"]) == ("approved", "operator", True)
    store.task_approve(waiting["task_id"])
    assert store.continuation_view(waiting["task_id"])["next_owner"] == "supervisor"
    rejected = prepare(store, work_ref="w-rej")
    resolve(store, rejected["task_id"], "reject")
    assert store.continuation_view(rejected["task_id"])["ready"] is False
    before = counts(store)
    store.continuation_view(waiting["task_id"])
    assert counts(store) == before


# -- 14: migration ----------------------------------------------------------------------------------

def test_the_migration_is_additive_backed_up_and_refused_by_prior_code(ready, workspace):
    with solar_state.session(ready, auto_backup=False) as opened:
        made = prepare(opened)
        before = [tuple(r) for r in opened.conn.execute("SELECT id, row_version, frontmatter FROM tasks")]
        opened.conn.execute("DROP TABLE task_input_questions")
        opened.conn.execute("DROP TABLE continuation_messages")
        opened.conn.execute("DROP TABLE continuation_receipts")
        opened.conn.execute("DROP TABLE continuations")
        opened.conn.execute("PRAGMA user_version = 9")
    with pytest.raises(solar_state.StateUnavailable, match="migration has not run"):
        with solar_state.session(ready):
            pass
    with solar_state.cutover(ready) as cut:
        result = cut.upgrade_schema()
    assert result["from_version"] == 9 and result["to_version"] == solar_state.SCHEMA_VERSION == 13 and result["backup"]
    with solar_state.session(ready, auto_backup=False) as opened:
        assert [tuple(r) for r in opened.conn.execute("SELECT id, row_version, frontmatter FROM tasks")] == before
        assert opened.conn.execute("SELECT COUNT(*) FROM continuations").fetchone()[0] == 0
        assert made["task_id"]


def test_code_that_speaks_the_previous_schema_cannot_open_a_migrated_runtime(ready, workspace, monkeypatch):
    with solar_state.session(ready, auto_backup=False) as opened:
        approved(opened)
    monkeypatch.setattr(solar_state, "SCHEMA_VERSION", 10)
    with pytest.raises(solar_state.StateUnavailable, match="v13, this code speaks v10"):
        with solar_state.session(ready):
            pass
    with solar_state.cutover(ready) as cut:
        with pytest.raises(solar_state.StateUnavailable, match="newer than this code"):
            cut.upgrade_schema()


@pytest.mark.parametrize("claim", ["named", "automatic"])
def test_write_lock_contention_crosses_the_deadline_without_admission(ready, workspace, monkeypatch, claim):
    with solar_state.session(ready, auto_backup=False) as opened:
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        made = approved(opened, claim_before=deadline.isoformat())
    before_lock, after_lock = threading.Event(), threading.Event()
    attempted, outcomes, errors = threading.Event(), [], []
    real_transaction = solar_state._transaction
    from contextlib import contextmanager

    @contextmanager
    def observed_transaction(conn):
        attempted.set()
        with real_transaction(conn) as locked:
            assert after_lock.is_set()
            yield locked

    def clock():
        assert after_lock.is_set()  # No deadline clock from before obtaining the write lock.
        return deadline

    monkeypatch.setattr(solar_state, "_transaction", observed_transaction)
    monkeypatch.setattr(solar_state, "_continuation_now", clock)

    def worker():
        try:
            with solar_state.session(ready, auto_backup=False) as opened:
                before_lock.set()
                outcomes.append(opened.task_claim_detail(made["task_id"], "w") if claim == "named"
                                else opened.task_claim_next_detail("w"))
        except Exception as exc:
            errors.append(exc)

    blocker = sqlite3.connect(solar_state.db_path(ready), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    thread = threading.Thread(target=worker)
    try:
        thread.start()
        assert before_lock.wait(5) and attempted.wait(5)
        assert not outcomes
        after_lock.set()  # The clock crosses the deadline while BEGIN IMMEDIATE is waiting.
        blocker.execute("COMMIT")
    finally:
        blocker.close()
        thread.join(10)
    assert not thread.is_alive() and not errors
    assert outcomes[0].get("claimed", False) is False and outcomes[0].get("task") is None
    with solar_state.session(ready, auto_backup=False) as opened:
        assert opened.task_status(made["task_id"]) == "queued"
        assert opened.conn.execute("SELECT first_claim_at FROM continuations").fetchone()[0] is None
        assert opened.conn.execute("SELECT COUNT(*) FROM execution_reservations").fetchone()[0] == 0


@pytest.mark.parametrize("claim", ["named", "automatic"])
def test_first_claim_marker_rolls_back_when_activation_fails(store, monkeypatch, claim):
    made = approved(store)
    original = solar_state._move

    def fail_after_move(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("crash after reservation and activation, before commit")

    with monkeypatch.context() as patch:
        patch.setattr(solar_state, "_move", fail_after_move)
        with pytest.raises(RuntimeError, match="crash"):
            if claim == "named":
                store.task_claim_detail(made["task_id"], "w")
            else:
                store.task_claim_next_detail("w")
    assert store.task_status(made["task_id"]) == "queued"
    assert store.conn.execute("SELECT first_claim_at FROM continuations").fetchone()[0] is None
    assert store.conn.execute("SELECT COUNT(*) FROM execution_reservations").fetchone()[0] == 0
    assert store.task_claim_detail(made["task_id"], "w")["claimed"]


@pytest.mark.parametrize("expires_at", ["after_target", "before_consume"])
def test_a_drain_target_expiring_during_this_scan_does_not_block_independent_work(store, monkeypatch, expires_at):
    deadline = datetime.now(timezone.utc) + timedelta(hours=1)
    made = approved(store, claim_before=deadline.isoformat())
    store.task_set(made["task_id"], "created", '"2000-01-01T00:00:00Z"')
    store.conn.execute("INSERT INTO claim_waits (task_id, first_blocked_at, reason) VALUES (?, ?, ?)",
                       (made["task_id"], "2000-01-01T00:00:00Z", "global_capacity"))
    independent = store.task_create([("title", '"Independent"'), ("object", '"o"'),
                                    ("scope", '"s"'), ("effect", '"e"')], "\n# Independent\n\nDo it\n", status="queued")
    clock = [deadline - timedelta(seconds=1)]
    real_target, real_consume = solar_state._drain_target, solar_state._continuation_consume

    def select_target(*args, **kwargs):
        target = real_target(*args, **kwargs)
        if expires_at == "after_target":
            clock[0] = deadline
        return target

    def consume(*args, **kwargs):
        if expires_at == "before_consume":
            clock[0] = deadline
        return real_consume(*args, **kwargs)

    monkeypatch.setattr(solar_state, "_continuation_now", lambda: clock[0])
    monkeypatch.setattr(solar_state, "_drain_target", select_target)
    monkeypatch.setattr(solar_state, "_continuation_consume", consume)
    assert store.task_claim_next_detail("w")["task"]["id"] == independent
    assert store.conn.execute("SELECT COUNT(*) FROM claim_waits WHERE task_id = ?", (made["task_id"],)).fetchone()[0] == 0



def test_actual_prior_revision_entry_points_cannot_open_or_claim_new_schema(ready, workspace, tmp_path):
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[4]
    path = "core/skills/solar-state/scripts/solar_state.py"
    prior = subprocess.run(["git", "show", "16dadb8737af1104acbc29ceee0bc56674e8c9c0:" + path],
                           cwd=repo, capture_output=True, text=True)
    if prior.returncode:
        if os.environ.get("SOLAR_REQUIRE_PRIOR_REV") == "1":
            pytest.fail("Fetch pinned pre-continuation revision to run required compatibility validation")
        pytest.skip("Pinned pre-continuation revision unavailable in this checkout")
    old_module = tmp_path / "prior_solar_state.py"
    old_module.write_text(prior.stdout)
    with solar_state.session(ready, auto_backup=False) as opened:
        made = approved(opened)
    # Execute the actual prior module, not the current module with a patched version constant.
    script = r"""
import importlib.util, sys
spec = importlib.util.spec_from_file_location('prior_solar_state', sys.argv[1])
old = importlib.util.module_from_spec(spec)
spec.loader.exec_module(old)
assert old.SCHEMA_VERSION == 9
for opener in (old.session, old.read_session):
    try:
        with opener(sys.argv[2]) as store:
            store.task_claim_detail(sys.argv[3], 'old-worker')
    except old.StateUnavailable as exc:
        assert 'v13' in str(exc) and 'v9' in str(exc), str(exc)
    else:
        raise AssertionError('Prior code opened or claimed a continuation')
print('Prior v9 write/read entry points refuse v13 before claim')
"""
    env = dict(os.environ, PYTHONPATH=str(Path(solar_state.solar_runtime.__file__).parent))
    result = subprocess.run([sys.executable, "-c", script, str(old_module), str(ready), made["task_id"]],
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    with solar_state.session(ready, auto_backup=False) as opened:
        assert opened.task_status(made["task_id"]) == "queued"
        assert opened.conn.execute("SELECT first_claim_at FROM continuations").fetchone()[0] is None



def test_generic_edit_and_transition_cannot_queue_or_activate_a_continuation(store):
    task_id = prepare(store)["task_id"]
    for state in ("waiting", "approved"):
        if state == "approved":
            resolve(store, task_id)
        with pytest.raises(ContinuationError):
            store.task_transition(task_id, "queued")
        with pytest.raises(ContinuationError, match="task_approve"):
            store.task_update(task_id, expected_row_version=store.task_get(task_id)["row_version"],
                              allowed_status=("draft",), to_status="queued")
        assert store.task_status(task_id) == "draft"
    store.task_approve(task_id)
    with pytest.raises(ContinuationError):
        store.task_update(task_id, expected_row_version=store.task_get(task_id)["row_version"],
                          allowed_status=("queued",), to_status="active")
    assert store.task_status(task_id) == "queued"
    assert store.conn.execute("SELECT first_claim_at FROM continuations").fetchone()[0] is None
    assert store.conn.execute("SELECT COUNT(*) FROM execution_reservations").fetchone()[0] == 0


@pytest.mark.parametrize("key,value", [("recurring", "true"), ("executor", '"local"'),
                                       ("continuation_policy", "null"), ("state_home", '"x"')])
def test_public_set_refuses_binding_and_unsupported_kind_edits(store, key, value):
    task_id = prepare(store)["task_id"]
    before = store.task_export(task_id)
    with pytest.raises(ContinuationError):
        store.task_set(task_id, key, value)
    assert store.task_export(task_id) == before



def test_a_resolved_row_without_receipt_cannot_record_another_decision(store):
    made = prepare(store)
    store.conn.execute("UPDATE continuations SET state = 'approved'")
    with pytest.raises(ContinuationError) as caught:
        resolve(store, made["task_id"])
    assert caught.value.code == "continuation_already_resolved"
    assert not store.continuation_receipt(made["task_id"], "decision-1")["found"]



@pytest.mark.parametrize("claim", ["named", "automatic"])
@pytest.mark.parametrize("expired", [False, True])
def test_concurrent_resolution_claim_cancellation_and_expiry(ready, workspace, monkeypatch, claim, expired):
    with solar_state.session(ready, auto_backup=False) as opened:
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        made = prepare(opened, claim_before=deadline.isoformat())
        arguments = decision(opened, made["task_id"])
    barrier = threading.Barrier(7)
    wins, errors = [], []
    monkeypatch.setattr(solar_state, "_continuation_now",
                        lambda: deadline if expired else deadline - timedelta(seconds=1))

    def run(kind, index):
        try:
            with solar_state.session(ready, auto_backup=False) as opened:
                barrier.wait(timeout=10)
                if kind == "resolve":
                    opened.continuation_resolve(dict(arguments, outcome="approve" if index % 2 else "reject",
                                                     request_key=f"race-{index}"))
                elif kind == "cancel":
                    opened.task_cancel(made["task_id"])
                else:
                    opened.task_approve(made["task_id"])
                    result = (opened.task_claim_detail(made["task_id"], f"w{index}") if claim == "named"
                              else opened.task_claim_next_detail(f"w{index}"))
                    if result.get("claimed") or result.get("task"):
                        wins.append(index)
        except (ContinuationError, solar_state.TransitionRefused):
            pass  # An explicit state/decision refusal is the expected losing outcome.
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=("resolve", n)) for n in range(4)]
    threads += [threading.Thread(target=run, args=("claim", n)) for n in range(2)]
    threads += [threading.Thread(target=run, args=("cancel", 0))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    assert not errors and all(not t.is_alive() for t in threads) and len(wins) <= 1
    with solar_state.session(ready, auto_backup=False) as opened:
        count = opened.conn.execute("SELECT COUNT(*) FROM continuation_receipts").fetchone()[0]
        marked = opened.conn.execute("SELECT COUNT(*) FROM continuations WHERE first_claim_at IS NOT NULL").fetchone()[0]
        assert count <= 1 and marked == len(wins)
        if expired:
            assert count == marked == 0
        if marked:
            assert opened.continuation_view(made["task_id"])["state"] == "approved"


def test_public_unset_and_create_refuse_the_binding_field(store):
    task_id = prepare(store)["task_id"]
    before = store.task_export(task_id)
    with pytest.raises(ContinuationError) as caught:
        store.task_unset(task_id, "continuation_policy")
    assert caught.value.code == "continuation_policy_immutable"
    assert store.task_export(task_id) == before
    forged = store.task_field(task_id, "continuation_policy")
    for status in ("draft", "queued"):
        with pytest.raises(ContinuationError) as caught:
            store.task_create([("title", '"forged"'), ("continuation_policy", forged)], status=status)
        assert caught.value.code == "continuation_policy_immutable"
    assert store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 1


def test_an_identical_retry_does_not_hide_a_diverged_draft(store):
    first = prepare(store)
    tamper(store, first["task_id"], "continuation_policy", solar_state._canonical_json(dict(
        solar_state.parse_continuation_policy(store.task_field(first["task_id"], "continuation_policy")),
        proposal_digest="b" * 64)))
    with pytest.raises(ContinuationError) as caught:
        prepare(store)
    assert caught.value.code == "continuation_binding_diverged"


def test_the_marker_is_never_written_over_a_broken_binding_or_twice(store):
    task_id = approved(store)["task_id"]
    drop_policy(store, task_id)
    with solar_state._transaction(store.conn) as conn:
        assert solar_state._continuation_consume(conn, task_id) == "continuation_policy_removed"
    assert store.conn.execute("SELECT first_claim_at FROM continuations").fetchone()[0] is None


def test_an_active_member_with_a_broken_binding_is_failed_and_frees_its_reservation(store):
    task_id = approved(store)["task_id"]
    assert store.task_claim_detail(task_id, "w")["claimed"]
    assert store.continuation_fail_broken(task_id) is None               # healthy: nothing changes
    assert store.task_status(task_id) == "active"
    drop_policy(store, task_id)
    failed = store.continuation_fail_broken(task_id)
    assert failed[0] == "continuation_policy_removed" and failed[1]     # the run a notice is bound to
    task = store.task_get(task_id)
    assert task["status"] == "error" and "error_code: continuation_policy_removed" in task["body"]
    assert store.conn.execute("SELECT COUNT(*) FROM execution_reservations").fetchone()[0] == 0
    assert store.continuation_fail_broken(task_id) is None               # already terminal


def test_a_waiting_draft_that_was_edited_is_not_reported_as_the_same_preparation(store):
    first = prepare(store)
    with solar_state._transaction(store.conn) as conn:
        task = store.task_get(first["task_id"])
        pairs = task["frontmatter"]
        solar_state._set_pair(pairs, "scope", ' "something else"')
        solar_state._write_task(conn, first["task_id"], task["status"], pairs, task["body"], insert=False)
    with pytest.raises(ContinuationError) as caught:
        prepare(store)
    assert caught.value.code == "continuation_fingerprint_diverged"


def test_a_runtime_already_at_the_first_continuation_schema_upgrades_in_place(ready, workspace):
    """The first version of this change was installed once at v10: v12 adds to it, rewriting nothing."""
    with solar_state.session(ready, auto_backup=False) as opened:
        made = approved(opened)
        opened.conn.execute("DROP TABLE task_input_questions")
        opened.conn.execute("DROP TABLE continuation_messages")
        opened.conn.execute("DROP INDEX IF EXISTS continuation_messages_ref")
        opened.conn.execute("ALTER TABLE continuations DROP COLUMN question")
        opened.conn.execute("PRAGMA user_version = 10")
        receipts = [tuple(r) for r in opened.conn.execute("SELECT * FROM continuation_receipts")]
    with pytest.raises(solar_state.StateUnavailable, match="migration has not run"):
        with solar_state.session(ready):
            pass
    with solar_state.cutover(ready) as cut:
        result = cut.upgrade_schema()
    assert result["from_version"] == 10 and result["to_version"] == 13 and result["backup"]
    with solar_state.session(ready, auto_backup=False) as opened:
        assert [tuple(r) for r in opened.conn.execute("SELECT * FROM continuation_receipts")] == receipts
        assert opened.continuation_view(made["task_id"])["question"] is None
        assert opened.conn.execute("SELECT COUNT(*) FROM continuation_messages").fetchone()[0] == 0
