"""The continuity loop: a wait's question, what was exchanged about it, and how a reply is matched.

Disposable runtime and workspace; no Telegram, no model. The gateway, the sender and the terminal are
exercised in their own test files; here the store and the matching rules.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import continuation_inbox
import solar_state
from solar_state import ContinuationError

PROPOSAL = "a" * 64
CHAT = "4242"


@pytest.fixture
def workspace(ready):
    root = Path(os.environ["SOLAR_WORKSPACE"])
    (root / "planets" / "solar").mkdir(parents=True)
    return root


@pytest.fixture
def store(ready, workspace):
    with solar_state.session(ready, auto_backup=False) as opened:
        yield opened


def prepare(store, step="step-1", question="Ship the weekly report to the team?", **over):
    args = dict(planet="solar", work_ref="work-1", step_id=step, title=f"Report {step}",
                instructions="Write the weekly report.",
                fields=dict(object='"report"', scope='"workspace"', effect='"one file"',
                            planet='"solar"', priority="normal"),
                proposal_ref=f"proposal-{step}", proposal_digest=PROPOSAL, question=question, actor="test")
    args.update(over)
    return store.continuation_prepare(**args)


def asked(store, step="step-1", message_ref="900", **over):
    made = prepare(store, step=step, **over)
    store.continuation_record_question(made["task_id"], channel="telegram", conversation=CHAT,
                                       message_ref=message_ref, text="the question as sent")
    return made


def reply(store, text, message_ref="901", reply_to="900", lang="en"):
    """By default an answer replies to the first question (message 900), as a person swipes to reply."""
    return continuation_inbox.handle(store, channel="telegram", conversation=CHAT, message_ref=message_ref,
                                     reply_to_ref=reply_to, text=text, lang=lang)


# -- the question --------------------------------------------------------------------------------------

def test_the_question_is_stored_with_the_wait_and_part_of_its_identity(store):
    made = prepare(store)
    assert store.continuation_view(made["task_id"])["question"] == "Ship the weekly report to the team?"
    assert prepare(store)["created"] is False                         # identical retry
    with pytest.raises(ContinuationError) as caught:
        prepare(store, question="Another question?")
    assert caught.value.code == "continuation_conflict"


def test_a_wait_without_a_question_keeps_exactly_the_preparation_identity_it_had(store):
    plain = prepare(store, question=None)
    prep = solar_state.continuation_prep_input(
        dict(object='"report"', scope='"workspace"', effect='"one file"', planet='"solar"', priority="normal"),
        "Report step-1", "Write the weekly report.", "proposal-step-1", PROPOSAL, None, None)
    assert "question" not in prep
    assert plain["prep_fingerprint"] == solar_state.continuation_prep_fingerprint(prep)
    assert store.continuation_view(plain["task_id"])["question"] is None


@pytest.mark.parametrize("bad", ["", "   ", "x" * 1001, "bell\x07", 7])
def test_a_question_is_short_plain_text(store, bad):
    with pytest.raises(ContinuationError) as caught:
        prepare(store, question=bad)
    assert caught.value.code == "continuation_invalid"
    assert store.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


# -- what was sent -------------------------------------------------------------------------------------

def test_a_sent_question_is_recorded_once_with_what_it_referred_to(store):
    made = prepare(store)
    assert store.continuation_record_question(made["task_id"], channel="telegram", conversation=CHAT,
                                              message_ref="900", text="q") is True
    assert store.continuation_record_question(made["task_id"], channel="telegram", conversation=CHAT,
                                              message_ref="900", text="q") is False
    row = store.conn.execute("SELECT * FROM continuation_messages").fetchone()
    assert (row["direction"], row["kind"], row["message_ref"]) == ("out", "question", "900")
    assert (row["proposal_digest"], row["task_fingerprint"], row["revision"]) == (
        PROPOSAL, made["task_fingerprint"], 1)
    with pytest.raises(ContinuationError):
        store.continuation_record_question("nope", channel="telegram", conversation=CHAT, message_ref="1", text="q")


def test_only_waits_that_can_still_be_decided_are_open(store):
    made = asked(store)
    assert [w["task_id"] for w in store.continuation_open_questions("telegram", CHAT)] == [made["task_id"]]
    assert store.continuation_open_questions("telegram", "other-chat") == []
    assert store.continuation_open_questions("whatsapp", CHAT) == []
    reply(store, "yes")
    assert store.continuation_open_questions("telegram", CHAT) == []          # decided
    assert store.continuation_pending() == []


def test_a_deadline_that_passed_closes_the_question(store, monkeypatch):
    asked(store, claim_before="2030-01-01T00:00:00+00:00")
    assert len(store.continuation_open_questions("telegram", CHAT)) == 1
    monkeypatch.setattr(solar_state, "_continuation_now",
                        lambda: solar_state._instant("2031-01-01T00:00:00+00:00"))
    assert store.continuation_open_questions("telegram", CHAT) == []
    assert store.continuation_pending() == []


# -- matching and classifying a reply ---------------------------------------------------------------------

@pytest.mark.parametrize("text,kind,rest", [
    ("yes", "yes", ""), ("Sí, adelante", "yes", "adelante"), ("OK go", "comment", "OK go"), ("ok", "comment", "ok"),
    ("no, falta el presupuesto", "no", "falta el presupuesto"), ("Rechazar.", "no", ""),
    ("noted, thanks", "comment", "noted, thanks"), ("maybe yes", "comment", "maybe yes"),
    ("¿y si lo movemos al lunes?", "comment", "¿y si lo movemos al lunes?"), ("", "comment", ""),
])
def test_only_a_clear_first_word_decides(text, kind, rest):
    assert continuation_inbox.classify(text) == (kind, rest)


def test_a_yes_records_the_decision_bound_to_what_the_question_said(store):
    made = asked(store)
    out = reply(store, "yes, ship it", reply_to="900")
    assert out["handled"] and out["result"] == "approved" and "approved" in out["reply_text"]
    receipt = out["receipt"]
    assert receipt["via"] == "gateway_telegram" and receipt["comment"] == "ship it"
    assert receipt["request_key"] == f"telegram:{CHAT}:901"
    assert receipt["proposal_digest"] == PROPOSAL and receipt["task_fingerprint"] == made["task_fingerprint"]
    kinds = [(r["direction"], r["kind"]) for r in store.conn.execute("SELECT * FROM continuation_messages ORDER BY id")]
    assert kinds == [("out", "question"), ("in", "decision")]
    assert store.continuation_view(made["task_id"])["state"] == "approved"
    assert store.task_status(made["task_id"]) == "draft"               # nothing was queued or run


def test_a_no_records_a_rejection_in_spanish_when_asked_to(store):
    asked(store)
    out = reply(store, "no, falta el presupuesto", reply_to="900", lang="es")
    assert out["result"] == "rejected" and out["reply_text"].startswith("Registrado: rechazado")
    assert out["receipt"]["comment"] == "falta el presupuesto"


def test_free_text_is_a_comment_and_the_wait_stays_open(store):
    made = asked(store)
    out = reply(store, "Can we add the Q3 numbers first?")
    assert out["result"] == "comment" and "stays open" in out["reply_text"]
    view = store.continuation_view(made["task_id"])
    assert view["state"] == "waiting" and view["condition"] == "waiting"
    assert [c["text"] for c in view["comments"]] == ["Can we add the Q3 numbers first?"]
    assert view["comments"][0]["channel"] == "telegram"
    assert store.task_status(made["task_id"]) == "draft"
    assert reply(store, "yes", message_ref="905")["result"] == "approved"  # the same wait can still be decided
    with pytest.raises(ContinuationError) as caught:
        store.continuation_comment(made["task_id"], channel="telegram", conversation=CHAT, message_ref="9",
                                   text="too late")
    assert caught.value.code == "continuation_already_resolved"


def test_a_redelivered_message_changes_nothing_twice(store):
    made = asked(store)
    first = reply(store, "yes", message_ref="901")
    assert first["result"] == "approved"
    again = reply(store, "yes", message_ref="901", reply_to=None)
    assert again["handled"] and again["result"] == "duplicate"            # recognised, never passed on
    assert store.conn.execute("SELECT COUNT(*) FROM continuation_receipts").fetchone()[0] == 1
    comment_task = asked(store, step="step-2", message_ref="910")
    reply(store, "any text", message_ref="911", reply_to="910")
    reply(store, "any text", message_ref="911", reply_to="910")
    assert len(store.continuation_view(comment_task["task_id"])["comments"]) == 1
    assert made["task_id"] != comment_task["task_id"]


def test_without_a_reply_target_several_open_questions_are_never_guessed(store):
    one, two = asked(store, "step-1", "900"), asked(store, "step-2", "910")
    out = reply(store, "yes", reply_to=None)
    assert out["handled"] and out["result"] == "ambiguous"
    assert "Report step-1" in out["reply_text"] and "Report step-2" in out["reply_text"]
    assert store.continuation_view(one["task_id"])["state"] == "waiting"
    assert store.continuation_view(two["task_id"])["state"] == "waiting"


def test_a_reply_to_a_question_message_picks_that_question(store):
    one, two = asked(store, "step-1", "900"), asked(store, "step-2", "910")
    assert reply(store, "no", reply_to="910")["result"] == "rejected"
    assert store.continuation_view(two["task_id"])["state"] == "rejected"
    assert store.continuation_view(one["task_id"])["state"] == "waiting"


def test_a_reply_to_some_other_message_is_ordinary_conversation(store):
    asked(store)
    assert reply(store, "yes", reply_to="5") == dict(handled=False)
    assert reply(store, "yes")["result"] == "approved"


def test_nothing_open_means_the_router_handles_the_message(store):
    assert reply(store, "yes") == dict(handled=False)
    assert continuation_inbox.handle(store, channel="telegram", conversation="other", message_ref="1",
                                     reply_to_ref=None, text="yes") == dict(handled=False)


def test_an_answer_to_a_proposal_that_changed_is_refused_not_applied(store):
    made = asked(store)
    store.conn.execute("UPDATE continuations SET revision = revision + 1 WHERE id = ?", (made["continuation_id"],))
    out = reply(store, "yes")
    assert out["result"] == "stale" and "Nothing was decided" in out["reply_text"]
    assert store.conn.execute("SELECT state FROM continuations").fetchone()[0] == "waiting"


def test_a_decision_made_elsewhere_is_reported_not_overwritten(store):
    made = asked(store)
    store.continuation_resolve(dict(task_id=made["task_id"], outcome="reject", request_key="native-1",
                                    proposal_digest=PROPOSAL, task_fingerprint=made["task_fingerprint"],
                                    expected_revision=1), via="native_form")
    closed = reply(store, "yes")                                         # closed: told so, nothing applied
    assert closed["result"] == "closed" and store.continuation_view(made["task_id"])["state"] == "rejected"


# -- how a decision arrived ---------------------------------------------------------------------------------

def test_every_receipt_says_how_it_arrived_and_keeps_its_comment(store):
    made = prepare(store)
    receipt = store.continuation_resolve(
        dict(task_id=made["task_id"], outcome="approve", request_key="k", proposal_digest=PROPOSAL,
             task_fingerprint=made["task_fingerprint"], expected_revision=1), via="operator_cli", comment="seen")
    assert receipt["via"] == "operator_cli" and receipt["comment"] == "seen"
    assert store.continuation_receipt(made["task_id"], "k")["receipt"]["via"] == "operator_cli"
    default = prepare(store, step="step-2")
    assert store.continuation_resolve(
        dict(task_id=default["task_id"], outcome="reject", request_key="k2", proposal_digest=PROPOSAL,
             task_fingerprint=default["task_fingerprint"], expected_revision=1))["via"] == "native_form"


def test_pending_lists_waits_oldest_first_with_their_question(store):
    first, second = prepare(store, step="step-1"), prepare(store, step="step-2", question=None)
    rows = store.continuation_pending()
    assert [r["task_id"] for r in rows] == [first["task_id"], second["task_id"]]
    assert rows[0]["question"] and rows[1]["question"] is None
    store.continuation_resolve(dict(task_id=first["task_id"], outcome="reject", request_key="k",
                                    proposal_digest=PROPOSAL, task_fingerprint=first["task_fingerprint"],
                                    expected_revision=1))
    assert [r["task_id"] for r in store.continuation_pending()] == [second["task_id"]]


def test_without_a_reply_target_a_sentence_never_decides(store):
    made = asked(store)
    out = reply(store, "no, cancel the other thing", reply_to=None, message_ref="920")
    assert out["result"] == "comment" and "reply to the question's own message" in out["reply_text"]
    assert reply(store, "ok thanks", reply_to=None, message_ref="921")["result"] == "comment"
    assert store.continuation_view(made["task_id"])["state"] == "waiting"
    assert reply(store, "No.", reply_to=None, message_ref="922")["result"] == "comment"      # not even the bare word, without a target
    assert reply(store, "No.")["result"] == "rejected"                   # replying to the question does


def test_a_late_answer_to_a_closed_question_is_told_so_and_decides_nothing(store):
    made = asked(store)
    assert reply(store, "yes")["result"] == "approved"
    late = reply(store, "no", message_ref="950", reply_to="900")
    assert late["handled"] and late["result"] == "closed" and "already has a decision" in late["reply_text"]
    assert store.continuation_view(made["task_id"])["state"] == "approved"
    assert reply(store, "yes", message_ref="960", reply_to="12345") == dict(handled=False)  # some unrelated message


def test_a_question_without_a_message_id_is_never_matched(store):
    made = prepare(store)
    store.continuation_record_question(made["task_id"], channel="telegram", conversation=CHAT,
                                       message_ref=None, text="q")
    assert store.continuation_open_questions("telegram", CHAT) == []
    assert reply(store, "yes") == dict(handled=False)


def test_a_late_answer_to_an_expired_question_says_the_time_passed(store, monkeypatch):
    asked(store, claim_before="2030-01-01T00:00:00+00:00")
    monkeypatch.setattr(solar_state, "_continuation_now", lambda: solar_state._instant("2031-01-01T00:00:00+00:00"))
    late = reply(store, "yes")
    assert late["result"] == "closed" and "time to decide" in late["reply_text"]


def test_a_reply_to_an_older_question_of_a_still_open_wait_still_counts(store):
    made = asked(store, message_ref="900")
    store.continuation_record_question(made["task_id"], channel="telegram", conversation=CHAT,
                                       message_ref="930", text="asked again")
    out = reply(store, "yes", message_ref="931", reply_to="900")
    assert out["result"] == "approved"


# -- review of 69c6f84 ---------------------------------------------------------------------------------

def test_comments_are_returned_whole_and_never_cut(store):
    made = asked(store)
    long = "x" * 1990 + " restriction: do not send before Friday"[:10]
    reply(store, long[:2000], message_ref="940", reply_to="900")
    seen = store.continuation_view(made["task_id"])["comments"]
    assert seen[0]["text"] == long[:2000] and len(seen[0]["text"]) == 2000


def test_an_answer_too_long_to_keep_whole_is_refused_and_nothing_is_recorded(store):
    made = asked(store)
    out = reply(store, "no " + "y" * 2100, message_ref="941")
    assert out["result"] == "too_long" and "2000" in out["reply_text"]
    assert store.continuation_view(made["task_id"])["comments"] == []
    assert store.continuation_view(made["task_id"])["state"] == "waiting"
    with pytest.raises(ContinuationError) as caught:
        store.continuation_resolve(dict(task_id=made["task_id"], outcome="approve", request_key="k",
                                        proposal_digest=PROPOSAL, task_fingerprint=made["task_fingerprint"],
                                        expected_revision=1), comment="z" * 2001)
    assert caught.value.code == "continuation_comment_too_long"
    assert store.continuation_view(made["task_id"])["state"] == "waiting"


def test_the_first_comment_never_disappears_behind_later_ones(store):
    made = asked(store)
    reply(store, "Do not send before Friday", message_ref="950", reply_to=None)
    for index in range(49):
        reply(store, f"note {index}", message_ref=str(951 + index), reply_to=None)
    comments = store.continuation_view(made["task_id"])["comments"]
    assert len(comments) == 50 and comments[0]["text"] == "Do not send before Friday"
    over = reply(store, "one more", message_ref="2000", reply_to=None)
    assert over["result"] == "limit" and "50" in over["reply_text"]
    assert len(store.continuation_view(made["task_id"])["comments"]) == 50
    assert reply(store, "yes", message_ref="2001")["result"] == "approved"          # deciding still works


def test_the_notice_snapshot_is_one_consistent_read(store):
    made = prepare(store)
    snap = store.continuation_notice_snapshot(made["task_id"])
    assert snap["view"]["condition"] == "waiting" and snap["task"]["id"] == made["task_id"]
    assert not store.conn.in_transaction


def test_an_answer_is_bound_to_what_the_notice_showed_not_to_a_restored_task(store):
    made = prepare(store)
    shown = dict(revision=1, digest=PROPOSAL, fingerprint="f" * 64)          # what a changed task showed
    store.continuation_record_question(made["task_id"], channel="telegram", conversation=CHAT,
                                       message_ref="970", text="q", binding=shown)
    out = reply(store, "yes", message_ref="971", reply_to="970")
    assert out["result"] == "stale" and store.continuation_view(made["task_id"])["state"] == "waiting"


@pytest.mark.parametrize("ref, expected", [("900", "already_sent"), (None, "sent_unlinked")])
def test_v11_upgrade_preserves_prior_sends(ready, workspace, ref, expected):
    with solar_state.session(ready, auto_backup=False) as store:
        made = asked(store, message_ref=ref)
        store.conn.execute("ALTER TABLE continuation_messages DROP COLUMN delivery")
        store.conn.execute("PRAGMA user_version = 11")
    with solar_state.cutover(ready) as cut:
        result = cut.upgrade_schema()
        assert result["from_version"] == 11 and result["to_version"] == 12 and result["backup"]
    with solar_state.session(ready, auto_backup=False) as store:
        assert store.continuation_reserve_question(made["task_id"], CHAT, None)["status"] == expected
        if ref:
            assert reply(store, "yes")["result"] == "approved"
