#!/usr/bin/env python3
"""Send the question of a continuation wait to the configured Telegram chat and record that it was sent.

A system notice, like the "waiting for authorization" notice: it goes only to the configured chat
(never to a chat the caller names), carries the question the planet wrote and the proposal it is about,
and does not touch the wait. Sending is best effort and never changes the wait. What was sent is stored
with the wait (with the proposal digest, task fingerprint and revision it referred to, so an answer is
bound to those) and appended to the router's conversation log for the chat.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import operations

_SKILLS = Path(__file__).resolve().parents[2]

TEXTS = {
    "en": "Question about: {title}\n\n{question}\n\nObject: {object}\nScope: {scope}\nEffect: {effect}\n"
          "Proposal: {proposal} ({digest})\n"
          "Reply to this message: yes or no, with an optional comment. Any other text is kept as a comment.",
    "es": "Pregunta sobre: {title}\n\n{question}\n\nObjeto: {object}\nAlcance: {scope}\nEfecto: {effect}\n"
          "Propuesta: {proposal} ({digest})\n"
          "Responde a este mensaje: sí o no, con un comentario opcional. Cualquier otro texto se guarda como comentario.",
}


def _text(lang: str, task: dict, question: str, proposal: str, digest: str) -> str:
    """The question plus what approving it would allow, so a yes is never given blind."""
    def shown(value):
        flat = " ".join(str(value or "—").split())
        return flat if len(flat) <= 500 else flat[:499] + "…"
    return TEXTS.get(lang, TEXTS["en"]).format(
        title=shown(task.get("title")), question=question, object=shown(task.get("object")),
        scope=shown(task.get("scope")), effect=shown(task.get("effect")), proposal=proposal, digest=digest[:12])


def send_question(task_id: str, *, lang: str = "en") -> dict:
    """{'status': 'sent'|'already_sent'|'no_question'|'not_configured'|'failed', ...}. Never raises."""
    import solar_state

    try:
        with solar_state.session() as store:
            view = store.continuation_view(task_id)
            task = store.task_get(task_id)
            if view is None or task is None or not view.get("question"):
                return dict(status="no_question")
            if view["state"] != "waiting":
                return dict(status="no_question")
            already = store.conn.execute(
                "SELECT 1 FROM continuation_messages WHERE continuation_id = ? AND direction = 'out' "
                "AND kind = 'question'", (view["continuation_id"],)).fetchone()
            if already:
                return dict(status="already_sent")
            text = _text(lang, task, view["question"], view["proposal_ref"], view["proposal_digest"])
        try:
            env, chat_id = operations._telegram_preflight({})
        except RuntimeError as exc:
            return dict(status="not_configured", reason=str(exc)[:200])
        env["TELEGRAM_PARSE_MODE"] = "none"
        env["SOLAR_TELEGRAM_PRINT_MESSAGE_ID"] = "1"
        script = _SKILLS / "solar-telegram" / "scripts" / "send_telegram.sh"
        proc = subprocess.run(["bash", str(script), text], capture_output=True, text=True, timeout=60,
                              cwd=str(operations.mcp_context.workspace()), env=env)
        if proc.returncode != 0:
            return dict(status="failed", reason=(proc.stderr or proc.stdout or "send failed").strip()[:200])
        message_ref = None
        for line in proc.stdout.splitlines():
            if line.startswith("MESSAGE_ID:"):
                message_ref = line.split(":", 1)[1].strip()
        operations._audit_send(chat_id, text, "continuation", None, None)
        with solar_state.session() as store:
            store.continuation_record_question(task_id, channel="telegram", conversation=chat_id,
                                               message_ref=message_ref, text=text)
        _log(chat_id, text)
        if message_ref is None:
            return dict(status="sent_unlinked", chat_id=chat_id,
                        reason="sent, but its Telegram message id was not read: a reply cannot be matched; "
                               "decide with the native form or `solar approve continuation.resolve`")
        return dict(status="sent", chat_id=chat_id, message_ref=message_ref)
    except Exception as exc:  # noqa: BLE001 - a notice must never fail the preparation that asked for it
        return dict(status="failed", reason=f"{type(exc).__name__}: {exc}"[:200])


def _log(chat_id: str, text: str) -> None:
    import sys

    router = str(_SKILLS / "solar-router" / "scripts")
    if router not in sys.path:
        sys.path.insert(0, router)
    import conversation_log

    conversation_log.append("telegram", chat_id, "assistant", text)
