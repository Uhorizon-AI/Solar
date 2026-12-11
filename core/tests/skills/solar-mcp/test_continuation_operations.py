"""Issue #209 through the public surface: discovery, native decision, receipts, queue, claim.

A disposable runtime and workspace; the client transport is a callback, as in test_confirmation.
No model is called: a wait is only a row, and the only "client" is the confirmation function.
"""
from __future__ import annotations

import json

import pytest

import mcp_approve
import mcp_gate
import mcp_server
import operator_approve
import operations
import approval_text
import solar_state
from mcp_helpers import call, docs, execute, run, search, stored

PROPOSAL = "e" * 64
CLIENT_CONSENT = True      # the task lifecycle operations run as they ship: on the client's own permission


@pytest.fixture
def env(solar_env):
    (solar_env.workspace / "planets" / "solar").mkdir(parents=True)
    return solar_env


def prepare_args(**over):
    args = dict(title="Send the report", instructions="Write the weekly report.", planet="solar",
                work_ref="work-1", step_id="step-1", proposal_ref="proposal-1", proposal_digest=PROPOSAL,
                object="report", scope="workspace", effect="one file")
    args.update(over)
    return args


def prepare(**over):
    body, error = call("solar_execute", dict(operation="continuation.prepare", arguments=prepare_args(**over)))
    assert not error, body
    return body["result"]


def view(task_id, **extra):
    return search(scope="tasks", task_id=task_id, view="continuation", **extra)


def resolve_args(task_id, outcome="approve", key="decision-1", **over):
    seen = view(task_id)["continuation"]
    args = dict(task_id=task_id, outcome=outcome, request_key=key, proposal_digest=seen["proposal_digest"],
                task_fingerprint=seen["task_fingerprint"], expected_revision=seen["revision"])
    args.update(over)
    return args


def wire(arguments, operation="continuation.resolve", confirm=None):
    message = dict(jsonrpc="2.0", id=7, method="tools/call", params=dict(
        name="solar_execute", arguments=dict(operation=operation, arguments=arguments)))
    answer = mcp_server.handle(message, confirm)
    if "error" in answer:
        return answer, None
    return answer, json.loads(answer["result"]["content"][0]["text"])


def native(arguments):
    """The decision as the client transport delivers it: the human accepts the form."""
    answer, payload = wire(arguments, confirm=lambda name, args, rid: True)
    return payload


# -- discovery ------------------------------------------------------------------------------------

def test_the_operations_are_discoverable_with_schema_and_contract(env):
    names = [r["name"] for r in search(scope="operations", query="continuation")["operations"]]
    assert names == ["continuation.prepare", "continuation.resolve"]
    for name in names:
        contract = docs(id=f"operation:{name}")
        assert contract
    resolve = operations.OPERATIONS["continuation.resolve"]
    assert resolve.authority == "A2" and resolve.client_consent is False and resolve.native_only
    assert resolve.gate_spec()["native_only"] is True and resolve.pre_confirm is not None
    assert operations.OPERATIONS["continuation.prepare"].client_consent is True
    assert "continuation" in mcp_server._VIEWS
    assert "continuation.resolve" in mcp_server.TOOLS["solar_execute"]["description"]
    assert "continuation.resolve" in operator_approve.ALLOWED          # the terminal is another human path
    contract = docs(id="operation:continuation.resolve")
    assert "native_elicitation" in contract["approval"] and "Generic grants are refused" in contract["approval"]


def test_a_generic_mcp_grant_still_cannot_decide_even_though_the_terminal_can(env):
    """The terminal path is its own command; through MCP only a native form decides."""
    task_id = prepare()["task_id"]
    call("solar_execute", dict(operation="continuation.resolve", arguments=resolve_args(task_id)))
    assert not mcp_approve.listing()


# -- preparation -----------------------------------------------------------------------------------

def test_prepare_is_a_draft_pair_and_an_identical_retry_changes_nothing(env):
    first = prepare()
    assert first["created"] and first["queued"] is False and first["activated"] is False
    assert stored(first["task_id"])["status"] == "draft"
    again = prepare()
    assert again["created"] is False and again["task_id"] == first["task_id"]
    conflict, error = call("solar_execute", dict(operation="continuation.prepare",
                                                 arguments=prepare_args(instructions="Different.")))
    assert error and conflict["code"] == "continuation_conflict"
    unsupported, error = call("solar_execute", dict(operation="continuation.prepare",
                                                    arguments=prepare_args(recurring=True)))
    assert error and unsupported["code"] == "invalid_arguments"


def test_a_bound_task_refuses_unsupported_edits_through_the_public_operations(env):
    task_id = prepare()["task_id"]
    row_version = stored(task_id)["row_version"]
    body, error = execute("task.schedule", dict(task_id=task_id, expected_row_version=row_version,
                                                scheduled_time="09:00", scheduled_timezone="Europe/Madrid",
                                                recurring=True))
    assert error and body["code"] == "continuation_task_kind_unsupported"
    assert stored(task_id)["row_version"] == row_version


# -- the native decision -----------------------------------------------------------------------------

def test_without_native_confirmation_nothing_is_recorded(env):
    task_id = prepare()["task_id"]
    args = resolve_args(task_id)
    refused, error = call("solar_execute", dict(operation="continuation.resolve", arguments=args))
    assert error and refused["refused"]["code"] == "approval_required"
    answer, payload = wire(args, confirm=None)                            # a transport without elicitation
    assert payload["refused"]["code"] == "approval_required"
    assert view(task_id)["continuation"]["state"] == "waiting"


def test_a_generic_exact_scope_grant_or_a_forged_id_cannot_decide(env):
    task_id = prepare()["task_id"]
    args = resolve_args(task_id)
    generic = mcp_approve.grant("continuation.resolve", args, 900, "generic exact-scope grant")
    refused, error = call("solar_execute", dict(operation="continuation.resolve", arguments=args,
                                                approval_id=generic["approval_id"]))
    assert error and refused["refused"]["code"] == "approval_not_native"
    forged, error = call("solar_execute", dict(operation="continuation.resolve", arguments=args,
                                               approval_id="0123456789abcdef"))
    assert error and forged["refused"]["code"] == "approval_unknown"
    lying = dict(args, provenance="native_elicitation")
    refused, error = call("solar_execute", dict(operation="continuation.resolve", arguments=lying))
    assert error and refused["code"] == "invalid_arguments"
    assert view(task_id)["continuation"]["state"] == "waiting"


def test_caller_actor_text_and_booleans_are_not_accepted(env):
    task_id = prepare()["task_id"]
    for extra in (dict(actor="louis"), dict(approved=True), dict(confirmed=True)):
        answer, _ = wire(dict(resolve_args(task_id), **extra), confirm=lambda *a: True)
        assert answer["error"]["code"] == -32602
    assert view(task_id)["continuation"]["state"] == "waiting"


def test_dismissing_the_form_is_not_a_rejection(env):
    task_id = prepare()["task_id"]
    answer, payload = wire(resolve_args(task_id, "reject"), confirm=lambda *a: False)
    assert answer["result"]["isError"]
    assert view(task_id)["continuation"]["state"] == "waiting"
    assert not [g for g in mcp_approve.listing() if g["tool"] == "continuation.resolve"]


def test_a_confirmed_decision_is_recorded_once_and_issues_a_native_grant(env):
    task_id = prepare()["task_id"]
    payload = native(resolve_args(task_id))
    assert payload["result"]["resolved"] and payload["result"]["queued"] is False
    receipt = payload["result"]["receipt"]
    assert receipt["outcome"] == "approve" and receipt["revision_after"] == 2
    grants = [g for g in mcp_approve.listing() if g["tool"] == "continuation.resolve"]
    assert len(grants) == 1 and grants[0]["consumed_at"]
    assert json.loads(next((env.runtime / "mcp" / "approvals").glob(f"{grants[0]['approval_id']}.json")).read_text())[
        "provenance"] == "native_elicitation"
    assert stored(task_id)["status"] == "draft"                          # a decision never queues


def test_stale_wrong_proposal_and_wrong_fingerprint_never_reach_the_form(env):
    task_id = prepare()["task_id"]
    asked = []

    def confirm(*args):
        asked.append(args)
        return True
    for over, code in ((dict(expected_revision=5), "continuation_revision_stale"),
                       (dict(proposal_digest="f" * 64), "continuation_proposal_mismatch"),
                       (dict(task_fingerprint="v2:" + "0" * 64), "continuation_fingerprint_mismatch")):
        answer, payload = wire(resolve_args(task_id, **over), confirm=confirm)
        assert payload["code"] == code
    assert not asked and view(task_id)["continuation"]["state"] == "waiting"


def test_a_resolved_request_is_refused_before_a_new_form_and_points_to_the_receipt(env):
    task_id = prepare()["task_id"]
    original = resolve_args(task_id, key="key-1")
    native(original)
    asked = []
    answer, payload = wire(original, confirm=lambda *a: asked.append(a) or True)
    assert payload["code"] == "continuation_already_resolved" and not asked
    assert payload["read"]["arguments"] == dict(scope="tasks", task_id=task_id, view="continuation",
                                                decision_key="key-1")
    answer, payload = wire(dict(original, outcome="reject", expected_revision=1), confirm=lambda *a: True)
    assert payload["code"] == "continuation_receipt_conflict"
    answer, payload = wire(resolve_args(task_id, key="key-2"), confirm=lambda *a: True)
    assert payload["code"] == "continuation_already_resolved"          # a late new resolution
    recovered = view(task_id, decision_key="key-1")
    assert recovered["receipt"]["found"] and recovered["receipt"]["receipt"]["outcome"] == "approve"


def test_a_lost_response_is_recovered_by_the_read_view_without_another_form(env, monkeypatch):
    task_id = prepare()["task_id"]
    args = resolve_args(task_id, key="lost")
    native(args)                                                       # the response is "lost" here
    asked = []
    before = [g["approval_id"] for g in mcp_approve.listing()]
    receipt = view(task_id, decision_key="lost")["receipt"]
    assert receipt["found"] and receipt["status"] == "recorded"
    assert [g["approval_id"] for g in mcp_approve.listing()] == before and not asked


def test_a_failure_after_the_grant_was_consumed_is_not_a_decision(env, monkeypatch):
    task_id = prepare()["task_id"]
    args = resolve_args(task_id, key="uncertain")

    def boom(point):
        if point == "after_resolution":
            raise RuntimeError("crash between consuming the grant and committing the decision")
    monkeypatch.setattr(solar_state, "_continuation_fault", boom)
    answer, payload = wire(args, confirm=lambda *a: True)
    assert answer["result"]["isError"]
    monkeypatch.setattr(solar_state, "_continuation_fault", None)
    consumed = [g for g in mcp_approve.listing() if g["tool"] == "continuation.resolve"]
    assert consumed and consumed[0]["consumed_at"]
    unconfirmed = view(task_id, decision_key="uncertain")
    assert unconfirmed["continuation"]["state"] == "waiting" and unconfirmed["receipt"]["status"] == "unconfirmed"
    # The consumed grant cannot be replayed; a new attempt needs a fresh explicit confirmation.
    replay, error = call("solar_execute", dict(operation="continuation.resolve", arguments=args,
                                               approval_id=consumed[0]["approval_id"]))
    assert error and replay["refused"]["code"] == "approval_consumed"
    assert native(args)["result"]["receipt"]["outcome"] == "approve"


def test_the_confirmation_text_is_built_from_what_is_stored(env):
    task_id = prepare()["task_id"]
    args = resolve_args(task_id, "reject")
    text, checkbox = approval_text.render("continuation.resolve", args, seconds=120, lang="en")
    for expected in ("REJECT", PROPOSAL, args["task_fingerprint"], "Expected revision: 1", "Send the report",
                     "cannot run"):
        assert expected in text
    assert checkbox == "I reject this exact proposal"
    text, checkbox = approval_text.render("continuation.resolve", resolve_args(task_id), seconds=120, lang="es")
    assert "APROBAR" in text and "no es autorización de ejecución" in text and checkbox.startswith("Apruebo")
    with pytest.raises(operations.OperationError) as caught:
        approval_text.render("continuation.resolve", dict(args, expected_revision=9), seconds=120, lang="en")
    assert caught.value.code == "continuation_revision_stale"


# -- the whole path: decision -> queue -> run authorization -> claim -------------------------------

def finish(task_id, queued_row_version):
    return run("task.authorize_run", dict(task_id=task_id, expected_row_version=queued_row_version))


@pytest.mark.parametrize("claim", ["named", "automatic"])
def test_decision_then_normal_approval_then_a_single_supervisor_claim(env, claim):
    made = prepare()
    task_id = made["task_id"]
    blocked, error = call("solar_execute", dict(operation="task.approve", arguments=dict(
        task_id=task_id, expected_row_version=stored(task_id)["row_version"])))
    assert error and blocked["code"] == "continuation_waiting"
    native(resolve_args(task_id))
    assert stored(task_id)["status"] == "draft"
    queued = run("task.approve", dict(task_id=task_id, expected_row_version=stored(task_id)["row_version"]))
    assert queued["to_status"] == "queued" and queued["awaiting_approval"] is True
    with solar_state.session() as store:
        assert store.task_claim_detail(task_id, "supervisor")["reason"] == "awaiting_approval"      # run authorization is separate
    finish(task_id, queued["row_version"])
    with solar_state.session() as store:
        if claim == "named":
            claimed = store.task_claim_detail(task_id, "supervisor")
            assert claimed["claimed"]
            token = claimed["token"]
            assert store.task_claim_detail(task_id, "other")["claimed"] is False
        else:
            result = store.task_claim_next_detail("supervisor")
            assert result["task"]["id"] == task_id
            token = result["token"]
            assert store.task_claim_next_detail("other")["task"] is None
        store.task_complete(task_id, token=token)
    final = view(task_id)["continuation"]
    assert final["condition"] == "consumed" and final["ready"] is False
    assert view(task_id, decision_key="decision-1")["receipt"]["found"]


def test_a_rejected_proposal_stays_a_readable_nonexecutable_draft(env):
    task_id = prepare()["task_id"]
    native(resolve_args(task_id, "reject"))
    body, error = call("solar_execute", dict(operation="task.approve", arguments=dict(
        task_id=task_id, expected_row_version=stored(task_id)["row_version"])))
    assert error and body["code"] == "continuation_rejected"
    detail = search(scope="tasks", task_id=task_id)
    assert detail["status"] == "draft" and detail["continuation"]["condition"] == "rejected"
    assert detail["continuation"]["next_owner"] == "planet" and not detail["continuation"]["ready"]
    assert search(scope="tasks", task_id=task_id, view="status")["continuation"]["reason"] == "continuation_rejected"


def test_decision_key_applies_only_to_the_continuation_view(env):
    task_id = prepare()["task_id"]
    body, error = call("solar_search", dict(scope="tasks", task_id=task_id, view="status", decision_key="k"))
    assert error and body["code"] == "invalid_arguments"
    body, error = call("solar_search", dict(scope="tasks", decision_key="k"))
    assert error and body["code"] == "invalid_arguments"
    plain = run("task.create", dict(title="Plain", instructions="x"))
    missing, error = call("solar_search", dict(scope="tasks", task_id=plain["id"], view="continuation"))
    assert error and missing["code"] == "continuation_not_found"



@pytest.mark.parametrize("failure", ["read", "render", "language", "checkbox", "footer"])
def test_native_transport_never_prompts_or_grants_without_exact_persisted_presentation(env, monkeypatch, failure):
    from io import StringIO
    task_id = prepare()["task_id"]
    args = resolve_args(task_id)
    original = approval_text._continuation_resolve

    def broken(copy, arguments):
        with monkeypatch.context() as patch:
            if failure == "read":
                def unavailable(*a, **k):
                    raise solar_state.StateUnavailable("temporary read failure")
                patch.setattr(solar_state, "read_session", unavailable)
            else:
                patch.setattr(approval_text, "_line", lambda *a, **k: 1 / 0)
            return original(copy, arguments)

    if failure in ("read", "render"):
        monkeypatch.setitem(approval_text.RENDERERS, "continuation.resolve", broken)
    elif failure == "language":
        monkeypatch.setattr(approval_text, "language", lambda: 1 / 0)
    else:
        monkeypatch.setattr(approval_text, "language", lambda: "en")
        copy = dict(approval_text.COPY["en"])
        if failure == "checkbox":
            del copy["continuation_checkbox_approve"]
        else:
            copy["footer"] = "{missing_field}"
        monkeypatch.setitem(approval_text.COPY, "en", copy)
    requests = [dict(jsonrpc="2.0", id=1, method="initialize", params=dict(capabilities=dict(elicitation={}))),
                dict(jsonrpc="2.0", id=2, method="tools/call", params=dict(name="solar_execute", arguments=dict(
                    operation="continuation.resolve", arguments=args)))]
    output = StringIO()
    mcp_server.serve(StringIO("".join(json.dumps(x) + "\n" for x in requests)), output)
    messages = [json.loads(line) for line in output.getvalue().splitlines()]
    assert not any(x.get("method") == "elicitation/create" for x in messages)
    response = next(x for x in messages if x.get("id") == 2)
    assert response["result"]["isError"]
    assert "continuation_confirmation_unavailable" in str(response)
    assert not [g for g in mcp_approve.listing() if g["tool"] == "continuation.resolve"]
    assert view(task_id)["continuation"]["state"] == "waiting"
    assert view(task_id, decision_key="decision-1")["receipt"]["status"] == "unconfirmed"



def test_presentation_does_not_mix_task_text_and_validation_from_different_snapshots(env, monkeypatch):
    task_id = prepare()["task_id"]
    args = resolve_args(task_id)
    with solar_state.session() as writer:
        writer.task_set(task_id, "object", '"spoofed visible object"')
    original_get = solar_state.Session.task_get
    restored = []

    def interleaved_get(store, wanted):
        task = original_get(store, wanted)
        if wanted == task_id and not restored:
            restored.append(True)
            # A different WAL writer restores the approved definition after the display read.
            with solar_state.session() as writer:
                writer.task_set(task_id, "object", '"report"')
        return task

    monkeypatch.setattr(solar_state.Session, "task_get", interleaved_get)
    with pytest.raises(operations.OperationError) as caught:
        approval_text.render("continuation.resolve", args, seconds=120, lang="en")
    assert restored and caught.value.code == "continuation_fingerprint_diverged"
    # The read snapshot ended even on refusal; a new presentation sees only the restored proposal.
    text, checkbox = approval_text.render("continuation.resolve", args, seconds=120, lang="en")
    assert "spoofed visible object" not in text and checkbox == "I approve this exact proposal"
    assert view(task_id)["continuation"]["state"] == "waiting"
    assert not [g for g in mcp_approve.listing() if g["tool"] == "continuation.resolve"]


def test_confirmation_read_transaction_ends_before_human_interaction(env):
    task_id = prepare()["task_id"]
    args = resolve_args(task_id)
    with solar_state.read_session() as store:
        snapshot = store.continuation_confirmation_snapshot(args)
        assert snapshot["task"]["id"] == task_id
        assert not store.conn.in_transaction


def test_the_decision_form_shows_what_the_task_would_do(env):
    task_id = prepare()["task_id"]
    text, _ = approval_text.render("continuation.resolve", resolve_args(task_id), seconds=120, lang="en")
    for expected in ("Scope: workspace", "Task effect: one file", "Instructions: Write the weekly report."):
        assert expected in text
    text, _ = approval_text.render("continuation.resolve", resolve_args(task_id), seconds=120, lang="es")
    assert "Alcance: workspace" in text and "Efecto de la tarea: one file" in text
    assert "Instrucciones: Write the weekly report." in text


def test_a_pre_confirmation_failure_of_any_confirmed_operation_is_reported_not_raised(env, monkeypatch):
    """The confirm step now runs inside the error handler for every A2 operation that asks for a form."""
    def refuse(name, arguments, request_id):
        raise operations.OperationError("form_unavailable", "no form could be built")

    reply = mcp_server.handle(dict(jsonrpc="2.0", id=7, method="tools/call", params=dict(
        name="solar_execute", arguments=dict(operation="telegram.send", arguments=dict(
            text="hello", chat_id="42")))), refuse)
    payload = json.loads(reply["result"]["content"][0]["text"])
    assert reply["result"]["isError"] and payload["code"] == "form_unavailable"
    assert not mcp_approve.listing()
