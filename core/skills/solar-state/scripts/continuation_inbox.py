#!/usr/bin/env python3
"""Match an incoming chat message to the question of a wait and record what it says.

Called by the gateway after n8n authenticated the person and the chat was checked against the
allowlist. This module trusts that; it never decides who is speaking. It only decides which question
a message answers, and whether the message is a decision or a comment:

* a first word that is a clear yes or no records that decision (the rest of the text is its comment),
  but only when the message replies to the question's own message; without a reply target nothing decides,
  since a bare "yes" may be meant for something else the router asked;
* anything else is kept as a comment and the wait stays open;
* a reply to a question's own message picks that question; without a reply target the only open
  question of the chat is used; several open questions are never guessed.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Optional

import solar_state

YES = frozenset({"yes", "approve", "approved", "si", "sí", "aprobar", "aprobado"})
NO = frozenset({"no", "reject", "rejected", "rechazar", "rechazado", "rechazo"})
_WORD = re.compile(r"^\W*([^\W\d_]+)\W*(.*)$", re.DOTALL)

TEXTS = {
    "en": dict(
        input_accepted="Answer received. The task will continue.",
        input_closed="This question is closed. The task was not changed.",
        input_invalid="That reply could not be accepted. Reply directly with a non-empty message of at most 2,000 characters.",
        decided_yes="Recorded: approved. {title}\nThe task can now be queued through the normal flow; nothing runs from this reply.",
        decided_no="Recorded: rejected. {title}",
        comment="Noted as a comment on: {title}\nReply yes or no to decide; the question stays open.",
        hint="To decide, reply to the question's own message with yes or no (a comment may follow).",
        seen="Already recorded; nothing changed.",
        gone="\"{title}\" is no longer open for a decision. Nothing was decided.",
        many="There are {n} open questions. Reply directly to the message of the one you mean:\n{items}",
        stale="That answer is not about the current proposal of \"{title}\" (it changed after the question was sent). Nothing was decided.",
        done="\"{title}\" already has a decision. Nothing changed.",
        expired="The time to decide \"{title}\" has passed. Nothing was decided.",
        unconfirmed="Could not confirm your answer. Check the decision before trying again.",
        failed="Your answer could not be recorded ({code}). Nothing was decided.",
        toolong="That answer is longer than {max} characters, so nothing was recorded. Shorten it and reply again.",
        limit="\"{title}\" already holds {max} comments. Decide it (reply yes or no) or use the terminal.",
    ),
    "es": dict(
        input_accepted="Respuesta recibida. La tarea continuará.",
        input_closed="Esta pregunta está cerrada.",
        input_invalid="No se pudo aceptar la respuesta. Responde directamente con un mensaje de entre 1 y 2.000 caracteres.",
        decided_yes="Registrado: aprobado. {title}\nLa tarea ya se puede encolar por el flujo normal; esta respuesta no ejecuta nada.",
        decided_no="Registrado: rechazado. {title}",
        comment="Anotado como comentario en: {title}\nResponde sí o no para decidir; la pregunta sigue abierta.",
        hint="Para decidir, responde al mensaje de la propia pregunta con sí o no (puede seguir un comentario).",
        seen="Ya estaba registrado; no cambió nada.",
        gone="\"{title}\" ya no está abierta a decisión. No se decidió nada.",
        many="Hay {n} preguntas abiertas. Responde directamente al mensaje de la que te refieres:\n{items}",
        stale="Esa respuesta no es sobre la propuesta actual de \"{title}\" (cambió después de enviar la pregunta). No se decidió nada.",
        done="\"{title}\" ya tiene una decisión. No cambió nada.",
        expired="Pasó el plazo para decidir \"{title}\". No se decidió nada.",
        unconfirmed="No he podido confirmar tu respuesta. Comprueba el estado de la decisión antes de volver a intentarlo.",
        failed="No se pudo registrar tu respuesta ({code}). No se decidió nada.",
        toolong="Esa respuesta supera {max} caracteres, así que no se registró nada. Acórtala y responde de nuevo.",
        limit="\"{title}\" ya tiene {max} comentarios. Decídela (responde sí o no) o usa la terminal.",
    ),
}


def settings_language(workspace: Optional[Path]) -> str:
    """`es` only when `.solar/settings.json` says Spanish; English otherwise."""
    try:
        data = json.loads((Path(workspace) / ".solar" / "settings.json").read_text(encoding="utf-8"))
        return "es" if isinstance(data, dict) and str(data.get("language", "")).lower().startswith("es") else "en"
    except Exception:  # noqa: BLE001 - a missing setting means English
        return "en"


def classify(text: str) -> tuple[str, str]:
    """('yes' | 'no' | 'comment', the comment text). Only the first word decides."""
    found = _WORD.match(text or "")
    word = found.group(1).lower() if found else ""
    if word in YES:
        return "yes", found.group(2).strip()
    if word in NO:
        return "no", found.group(2).strip()
    return "comment", (text or "").strip()


def handle(store, *, channel: str, conversation: str, message_ref: Optional[str], reply_to_ref: Optional[str],
           text: str, lang: str = "en", via: Optional[str] = None, open_waits: Optional[list[dict]] = None) -> dict:
    """{'handled': False} when nothing is waiting for this message (the router takes it as before);
    otherwise {'handled': True, 'reply_text': ..., 'result': ...}."""
    copy = TEXTS.get(lang, TEXTS["en"])
    via = via or f"gateway_{channel}"
    if channel == "telegram" and reply_to_ref:
        answer = store.task_input_answer(conversation, str(reply_to_ref), str(message_ref or ""), text)
        if answer is not None:
            result = answer["result"]
            message = {"accepted": "input_accepted", "duplicate": "seen",
                       "closed": "input_closed", "invalid": "input_invalid"}[result]
            return dict(handled=True, result=f"input_{result}", task_id=answer["task_id"],
                        reply_text=copy[message])
    if open_waits is None:
        open_waits = store.continuation_open_questions(channel, conversation)
    if message_ref and store.continuation_message_seen(channel, conversation, str(message_ref)):
        return dict(handled=True, result="duplicate", reply_text=copy["seen"])     # a redelivery: nothing again
    if reply_to_ref:
        closed = store.continuation_question_by_ref(channel, conversation, str(reply_to_ref))
        if closed is not None and not any(w["message_ref"] == str(reply_to_ref) for w in open_waits):
            # A late or repeated answer to a question that is no longer open: say so, decide nothing.
            key = {"expired": "expired", "closed": "gone"}.get(closed["state"], "done")
            return dict(handled=True, result="closed", task_id=closed["task_id"],
                        reply_text=copy[key].format(title=closed["title"]))
    if not open_waits:
        return dict(handled=False)
    if reply_to_ref:
        matching = [wait for wait in open_waits if wait["message_ref"] == str(reply_to_ref)]
        if not matching:
            return dict(handled=False)          # a reply to something else: ordinary conversation
        chosen = matching[0]
    elif len({wait["continuation_id"] for wait in open_waits}) == 1:
        chosen = open_waits[0]
    else:
        titles = list(dict.fromkeys(wait["title"] for wait in open_waits))
        items = "\n".join(f"- {title}" for title in titles[:8])
        return dict(handled=True, result="ambiguous", reply_text=copy["many"].format(n=len(titles), items=items))
    title = chosen["title"]
    kind, comment = classify(text)
    hint = False
    if kind != "comment" and not reply_to_ref:
        kind, comment, hint = "comment", (text or "").strip(), True     # no reply target: never a decision
    where = dict(channel=channel, conversation=conversation, message_ref=message_ref, text=text)
    try:
        if kind == "comment":
            store.continuation_comment(chosen["task_id"], channel=channel, conversation=conversation,
                                       message_ref=message_ref, text=text)
            return dict(handled=True, result="comment", task_id=chosen["task_id"],
                        reply_text=copy["comment"].format(title=title) + ("\n" + copy["hint"] if hint else ""))
        key = f"{channel}:{conversation}:{message_ref}" if message_ref else f"{channel}:{conversation}:sha256-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]}"
        receipt = store.continuation_resolve(
            dict(task_id=chosen["task_id"], outcome="approve" if kind == "yes" else "reject", request_key=key,
                 proposal_digest=chosen["proposal_digest"], task_fingerprint=chosen["task_fingerprint"],
                 expected_revision=chosen["revision"]),
            actor=f"{via}", channel=channel, via=via, comment=comment or None, message=where)
        return dict(handled=True, result="approved" if kind == "yes" else "rejected", task_id=chosen["task_id"],
                    receipt=receipt, reply_text=copy["decided_yes" if kind == "yes" else "decided_no"].format(title=title))
    except solar_state.ContinuationError as exc:
        code = exc.code
        if code == "continuation_comment_too_long":
            return dict(handled=True, result="too_long", reply_text=copy["toolong"].format(max=solar_state.CONTINUATION_COMMENT_MAX))
        if code == "continuation_comment_limit":
            return dict(handled=True, result="limit", reply_text=copy["limit"].format(
                title=title, max=solar_state.CONTINUATION_COMMENTS_MAX))
        if code in ("continuation_already_resolved", "continuation_receipt_conflict"):
            return dict(handled=True, result="already_resolved", reply_text=copy["done"].format(title=title))
        if code in ("continuation_proposal_mismatch", "continuation_fingerprint_mismatch",
                    "continuation_revision_stale", "continuation_binding_diverged"):
            return dict(handled=True, result="stale", reply_text=copy["stale"].format(title=title))
        if code == "continuation_expired":
            return dict(handled=True, result="expired", reply_text=copy["expired"].format(title=title))
        return dict(handled=True, result="failed", code=code, reply_text=copy["failed"].format(code=code))
