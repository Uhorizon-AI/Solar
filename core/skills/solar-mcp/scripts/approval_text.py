"""The human text of a confirmation: what the person is asked to approve.

Built only from the *validated* operation arguments and from the task as the
store holds it right now. Nothing the calling agent supplies as prose can reach
it (the operation schemas are closed, there is no summary field), and nothing
here grants or changes authority: the approval still binds the operation name,
the exact arguments, the workspace and the task `row_version` internally.

The text is short on purpose. Identifiers, hashes, row versions and empty fields
stay out of it; the full arguments stay in the server for validation, binding and
the gate audit. Only the language comes from configuration (`language` in
`.solar/settings.json`): English unless it is Spanish.
"""
from __future__ import annotations

import difflib
import functools
import os
import importlib.util
import json
import re
from pathlib import Path

import task_views
from mcp_context import OperationError, workspace

_LANGUAGE_PY = Path(__file__).resolve().parents[2] / "solar-client" / "scripts" / "console_language.py"

_EXCERPT = 400      # instructions shown when approving or creating a task
_VALUE = 160        # one changed field value
_DIFF_LINES = 4     # changed instruction lines listed in an edit
_DAYS = {
    "en": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "es": ("lun", "mar", "mié", "jue", "vie", "sáb", "dom"),
}
# C0/C1 controls (newline and tab aside) and characters that reorder or hide text.
_INVISIBLE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")

COPY = {
    "en": dict(
        child_policy="Writing child policy (exact approved templates)",
        approve_title="Approve this action",
        footer="Single use, valid {seconds} seconds. If it fails or is uncertain, a new approval is needed.",
        review_unreadable="Review metadata could not be verified.",
        task="Task", reason="Reason", effect="Effect", to="To", message="Message", format="Format",
        warn="Warning", none="(none)", unlimited="unlimited",
        archive_head="Archive task",
        archive_queued="the task is cancelled first (it will not run) and then archived; its history is kept.",
        archive_queued_rec="the recurrence is stopped (the task will not run again), then the task is archived; its history is kept.",
        archive_plain="the task is archived and keeps its history.",
        archive_active="refused while the task is running. Cancel it first and archive it once it stopped.",
        archive_done="refused: the task is already archived.",
        archive_guard="Also refused if another task waits on it or one of its subtasks is still running.",
        create_head="Create draft task", revise_head="Create draft revision",
        revision_of="Revises", create_effect="stores one draft. Nothing is queued or run; approving it is a separate step.",
        revise_effect="stores one draft copy of that task with its settings and schedule; the original is untouched. Nothing is queued or run.",
        instructions="Instructions", chars="{n} characters in total",
        update_head="Edit task", changes="Changes", no_diff="no difference from the stored task",
        update_planned="the task returns to draft and must be approved again. Nothing is queued or run.",
        update_draft="the stored draft is rewritten. Nothing is queued or run.",
        edit_active="refused: a running task keeps the instructions it started with.",
        executor="Executor", local_command="Local command", local_timeout="Local timeout",
        update_queued_rename="only the title changes. The task keeps its place in the queue and its approval; nothing is run.",
        update_queued_material="this changes what was approved. The task returns to draft, its approval is withdrawn and a worker will not take it until it is approved again. Results of earlier runs and the run count are kept. Nothing is run.",
        draft_head="Return task to draft",
        draft_effect="the queued or failed task returns directly to draft and its approval is withdrawn: a worker will not take it. Its id, instructions, schedule and history are kept. It needs a new approval to be queued again. Nothing is run.",
        draft_refused="refused: only a queued or failed task can be returned to draft.",
        edit_closed="refused: a task that is {status} is not edited; prepare a revision instead.",
        lines_changed="{n} lines changed",
        schedule_head="Schedule task", days="Days", time="Time", zone="Time zone", repeats="Repeats",
        yes="yes", no="no", every_day="every day", max_runs="at most {n} runs",
        start_windows="Eligible start windows", schedule_effect="stores the schedule. The task is not queued; approving it is a separate step.",
        schedule_planned="the task returns to draft and must be approved again.",
        approve_head="Approve task for execution", status="Status", declared="Declared effect", scope="Scope", object="Object",
        approve_effect="authorizes the task to run: it is queued with the instructions stored now and a worker will execute them. Editing it afterwards invalidates this approval.",
        approve_recurring="It then repeats on its schedule.",
        approve_refused="refused: only a draft or planned task can be approved.",
        authorize_head="Authorize a task to run", authorize_effect="lets this exact task run now: it is not confined to a read-only review, so it may write files, run commands or use the provider's own permissions. Editing it afterwards withdraws this authorization. A recurring task keeps it for every repeat while its content does not change.",
        authorize_refused="refused: only a queued task can be authorized to run.",
        cancel_head_now="Cancel task", cancel_head_req="Request task stop",
        cancel_now="the queued task is cancelled immediately and will not run.",
        cancel_req="this only records a request to stop. The task stays active until its worker stops it; work already done is not undone.",
        cancel_refused="refused: only a queued or active task can be cancelled.",
        requeue_head="Requeue task",
        requeue_effect="the task goes back to the queue and runs again with the same instructions; the recorded execution error is dropped.",
        requeue_refused="refused: only a task in error can be requeued.",
        send_head="Send Telegram message", send_effect="sends the message below outside this machine; it cannot be recalled.",
        parse_mode="interpreted as {mode}",
        continuation_head="Record a decision about a prepared proposal", continuation_planet="Planet",
        continuation_object="Object", continuation_scope="Scope", continuation_task_effect="Task effect", continuation_work="Work / step", continuation_outcome="Decision", continuation_proposal="Proposal",
        continuation_digest="Proposal digest", continuation_fingerprint="Task fingerprint",
        continuation_revision="Expected revision", continuation_deadline="First claim before",
        continuation_approve_word="APPROVE", continuation_reject_word="REJECT",
        continuation_approve_effect="records that this exact proposal is approved. It does not queue, approve or run the task, and it is not run authorization: those stay separate steps. The decision can be used once.",
        continuation_reject_effect="records that this exact proposal is rejected. The task stays a readable draft that cannot run. A decision cannot be changed afterwards.",
        continuation_missing="refused: no continuation is bound to that task.",
        continuation_mismatch="The stored proposal, fingerprint or revision differs from what is shown above, so this decision will be refused.",
        continuation_checkbox_approve="I approve this exact proposal", continuation_checkbox_reject="I reject this exact proposal",
        generic_head="Approve action", operation="Operation",
        missing="refused: the task was not found.",
        changed="This task changed after it was read, so this approval will be refused.",
        unreadable="The task could not be read, so the effect below could not be verified.",
        boundary_warning="The definition/history boundary is uncertain; the instructions shown may be partial. Inspect the stored task before approving.",
        state_home="State home", state_home_value="{planet} / {skill}: the task may also write in that skill's official state folder (nothing else outside the workspace)",
        access="Access", access_none="not declared: the task runs alone, with nothing else active",
        access_read="reads", access_write="writes", access_resources="holds exclusively",
        path_zone="Path zone", zone_note="declared, not verified",
        ask_note="read-only is a request to the client; its own settings can still allow writes (Codex with on-request approvals and an automatic reviewer, for example)",
        async_propose_head="Prepare the async execution configuration",
        async_apply_head="Apply the async execution configuration",
        async_capacity="Simultaneous tasks", async_providers="Limit per provider",
        async_wait="Wait before an exclusive task closes the line", async_profiles="Reader profiles",
        async_revision="Revision", async_kept="(as applied now)",
        async_propose_effect="writes a proposal file. Nothing changes until it is applied.",
        async_apply_effect="replaces the applied configuration with the prepared revision, only if the file still holds exactly this revision. Running tasks are never stopped; a lower capacity only limits new starts.",
        seconds="{n} seconds",
    ),
    "es": dict(
        child_policy="Política de hijas con escritura (plantillas exactas aprobadas)",
        approve_title="Aprobar esta acción",
        footer="Un solo uso, válida {seconds} segundos. Si falla o es incierta, hace falta una nueva aprobación.",
        review_unreadable="No se pudieron verificar los datos de revisión.",
        task="Tarea", reason="Motivo", effect="Efecto", to="Destinatario", message="Mensaje", format="Formato",
        warn="Aviso", none="(ninguno)", unlimited="sin límite",
        archive_head="Archivar tarea",
        archive_queued="la tarea se cancela primero (no se ejecutará) y después se archiva; conserva su historial.",
        archive_queued_rec="la repetición se detiene (la tarea no volverá a ejecutarse) y después se archiva; conserva su historial.",
        archive_plain="la tarea queda archivada y conserva su historial.",
        archive_active="se rechaza mientras la tarea se ejecuta. Cancélala primero y archívala cuando se haya detenido.",
        archive_done="se rechaza: la tarea ya está archivada.",
        archive_guard="También se rechaza si otra tarea depende de ella o si alguna subtarea sigue en curso.",
        create_head="Crear tarea en borrador", revise_head="Crear revisión en borrador",
        revision_of="Revisa", create_effect="guarda un borrador. No se encola ni se ejecuta nada; aprobarlo es un paso aparte.",
        revise_effect="guarda una copia en borrador de esa tarea con su configuración y programación; la original no cambia. No se encola ni se ejecuta nada.",
        instructions="Instrucciones", chars="{n} caracteres en total",
        update_head="Editar tarea", changes="Cambios", no_diff="sin diferencias con la tarea guardada",
        update_planned="la tarea vuelve a borrador y debe aprobarse de nuevo. No se encola ni se ejecuta nada.",
        update_draft="se reescribe el borrador guardado. No se encola ni se ejecuta nada.",
        edit_active="se rechaza: una tarea en ejecución conserva las instrucciones con las que empezó.",
        executor="Ejecutor", local_command="Comando local", local_timeout="Límite de tiempo local",
        update_queued_rename="solo cambia el título. La tarea conserva su sitio en la cola y su aprobación; no se ejecuta nada.",
        update_queued_material="esto cambia lo aprobado. La tarea vuelve a borrador, se retira su aprobación y ningún worker la tomará hasta que se apruebe de nuevo. Se conservan los resultados de ejecuciones anteriores y el contador de ejecuciones. No se ejecuta nada.",
        draft_head="Devolver tarea a borrador",
        draft_effect="la tarea en cola o fallida vuelve directamente a borrador y se retira su aprobación: ningún worker la tomará. Se conservan su id, instrucciones, programación e historial. Necesita una nueva aprobación para volver a la cola. No se ejecuta nada.",
        draft_refused="se rechaza: solo se devuelve a borrador una tarea en cola o fallida.",
        edit_closed="se rechaza: una tarea en estado {status} no se edita; prepara una revisión.",
        lines_changed="{n} líneas cambiadas",
        schedule_head="Programar tarea", days="Días", time="Hora", zone="Zona horaria", repeats="Repite",
        yes="sí", no="no", every_day="todos los días", max_runs="como máximo {n} ejecuciones",
        start_windows="Ventanas de inicio permitidas", schedule_effect="guarda la programación. La tarea no se encola; aprobarla es un paso aparte.",
        schedule_planned="la tarea vuelve a borrador y debe aprobarse de nuevo.",
        approve_head="Aprobar tarea para ejecución", status="Estado", declared="Efecto declarado", scope="Alcance", object="Objeto",
        approve_effect="autoriza su ejecución: se encola con las instrucciones guardadas ahora y un worker las ejecutará. Editarla después invalida esta aprobación.",
        approve_recurring="Después se repite según su programación.",
        approve_refused="se rechaza: solo se aprueba una tarea en borrador o planificada.",
        authorize_head="Autorizar la ejecución de una tarea", authorize_effect="deja que esta tarea exacta se ejecute ahora: no está confinada a una revisión de solo lectura, así que puede escribir archivos, ejecutar comandos o usar los permisos del proveedor. Editarla después retira esta autorización. Una tarea recurrente la conserva en cada repetición mientras su contenido no cambie.",
        authorize_refused="se rechaza: solo se autoriza una tarea en cola.",
        cancel_head_now="Cancelar tarea", cancel_head_req="Solicitar la parada de la tarea",
        cancel_now="la tarea en cola se cancela de inmediato y no se ejecutará.",
        cancel_req="solo registra una solicitud de parada. La tarea sigue activa hasta que su worker la detenga; lo ya hecho no se deshace.",
        cancel_refused="se rechaza: solo se cancela una tarea en cola o activa.",
        requeue_head="Reencolar tarea",
        requeue_effect="la tarea vuelve a la cola y se ejecuta de nuevo con las mismas instrucciones; se elimina el error de ejecución registrado.",
        requeue_refused="se rechaza: solo se reencola una tarea en error.",
        send_head="Enviar mensaje de Telegram", send_effect="envía el mensaje de abajo fuera de esta máquina; no se puede retirar.",
        parse_mode="interpretado como {mode}",
        continuation_head="Registrar una decisión sobre una propuesta preparada", continuation_planet="Planeta",
        continuation_object="Objeto", continuation_scope="Alcance", continuation_task_effect="Efecto de la tarea", continuation_work="Trabajo / paso", continuation_outcome="Decisión", continuation_proposal="Propuesta",
        continuation_digest="Digest de la propuesta", continuation_fingerprint="Huella de la tarea",
        continuation_revision="Revisión esperada", continuation_deadline="Primer claim antes de",
        continuation_approve_word="APROBAR", continuation_reject_word="RECHAZAR",
        continuation_approve_effect="registra que esta propuesta exacta queda aprobada. No encola, aprueba ni ejecuta la tarea, y no es autorización de ejecución: siguen siendo pasos separados. La decisión se usa una sola vez.",
        continuation_reject_effect="registra que esta propuesta exacta queda rechazada. La tarea sigue como borrador legible que no puede ejecutarse. Una decisión no se puede cambiar después.",
        continuation_missing="se rechaza: esa tarea no tiene una continuación.",
        continuation_mismatch="La propuesta, la huella o la revisión guardadas difieren de lo mostrado arriba, así que esta decisión será rechazada.",
        continuation_checkbox_approve="Apruebo esta propuesta exacta", continuation_checkbox_reject="Rechazo esta propuesta exacta",
        generic_head="Aprobar acción", operation="Operación",
        missing="se rechaza: no se encontró la tarea.",
        changed="La tarea cambió después de leerla, así que esta aprobación será rechazada.",
        unreadable="No se pudo leer la tarea, así que no se pudo verificar el efecto de abajo.",
        boundary_warning="La frontera entre definición e historial es incierta; las instrucciones mostradas pueden ser parciales. Revisa la tarea guardada antes de aprobar.",
        state_home="Carpeta de estado", state_home_value="{planet} / {skill}: la tarea puede escribir también en la carpeta de estado oficial de esa skill (nada más fuera del workspace)",
        access="Acceso", access_none="sin declarar: la tarea se ejecuta sola, sin nada más activo",
        access_read="lee", access_write="escribe", access_resources="reserva en exclusiva",
        path_zone="Zona de la ruta", zone_note="declarada, no verificada",
        ask_note="«solo lectura» es una petición al cliente; su propia configuración aún puede permitir escribir (Codex con aprobaciones on-request y un revisor automático, por ejemplo)",
        async_propose_head="Preparar la configuración de ejecución async",
        async_apply_head="Aplicar la configuración de ejecución async",
        async_capacity="Tareas simultáneas", async_providers="Límite por proveedor",
        async_wait="Espera antes de que una tarea exclusiva cierre la cola", async_profiles="Perfiles de lector",
        async_revision="Revisión", async_kept="(como está aplicada ahora)",
        async_propose_effect="escribe un archivo de propuesta. No cambia nada hasta que se aplique.",
        async_apply_effect="sustituye la configuración aplicada por la revisión preparada, solo si el archivo conserva exactamente esta revisión. Nunca detiene tareas en curso; una capacidad menor solo limita los nuevos arranques.",
        seconds="{n} segundos",
    ),
}


# ---------------------------------------------------------------------------
# language and text hygiene
# ---------------------------------------------------------------------------

@functools.lru_cache(maxsize=1)
def _tokens():
    """The console's language table, loaded once. solar-app reads it the same way."""
    spec = importlib.util.spec_from_file_location("console_language", _LANGUAGE_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def language() -> str:
    """`es` only when `.solar/settings.json` says Spanish; English otherwise."""
    try:
        data = json.loads((workspace() / ".solar" / "settings.json").read_text(encoding="utf-8"))
        return _tokens().effective_language(data.get("language") if isinstance(data, dict) else None)
    except Exception:  # noqa: BLE001 - a missing setting means English, never a failed prompt
        return "en"


def _escape(match) -> str:
    code = ord(match.group())
    return f"\\x{code:02x}" if code < 256 else f"\\u{code:04x}"


def _line(value, limit: int = 0) -> str:
    """One visible line: control and direction characters shown, whitespace collapsed."""
    text = " ".join(_INVISIBLE.sub(_escape, str(value if value is not None else "")).split())
    return text[:limit].rstrip() + "…" if limit and len(text) > limit else text


def _verbatim(value) -> str:
    """Exact text, line breaks kept; only characters that hide or reorder are made visible."""
    return _INVISIBLE.sub(_escape, str(value)).replace("\r\n", "\n")


def _quote(text: str) -> str:
    return "\n".join("  " + row for row in text.split("\n"))


# ---------------------------------------------------------------------------
# stored task facts
# ---------------------------------------------------------------------------

def _facts(task_id: str) -> dict | None:
    """The task as stored now, for the summary only. None when it cannot be read."""
    import solar_state

    try:
        with solar_state.read_session() as store:
            task = store.task_get(task_id)
            context = store.task_definition_context(task_id) if task is not None else None
        if task is None:
            return dict(missing=True)
        values = task_views._values(task)
        title = task["title"] or ""
        instructions = context["instructions"]
        return dict(title=title, status=task["status"], row_version=task["row_version"],
                    values=values, priority=task["priority"],
                    approval=solar_state.approval_state(task["frontmatter"], task["body"]),
                    object=task["object"] or "",
                    scope=task["scope"] or "", effect=task["effect"] or "",
                    recurring=str(values.get("recurring") or "").lower() == "true",
                    instructions=instructions.strip("\n").rstrip(), boundary=context["boundary"],
                    schedule=task_views._schedule(values))
    except Exception:  # noqa: BLE001 - the prompt must still appear, flagged as unverified
        return None


def _stored(arguments: dict):
    """(facts, notes) with the notes that apply to every task operation."""
    facts = _facts(arguments["task_id"])
    notes = []
    if facts is None:
        notes.append("unreadable")
    elif facts.get("missing"):
        notes.append("missing")
    elif "expected_row_version" in arguments and facts["row_version"] != arguments["expected_row_version"]:
        notes.append("changed")
    return facts, notes


def _head(copy: dict, title: str, rows: list, notes: list, extra: list = ()) -> str:
    out = [title]
    out += [f"{label}: {value}" for label, value in rows if value not in (None, "")]
    out += list(extra)
    out += [f"{copy['warn']}: {copy[note]}" for note in notes]
    return "\n".join(out)


def _excerpt(copy: dict, text: str) -> str:
    """One displayed line of at most `_EXCERPT` characters, escapes counted; then the original length."""
    flat = _line(text)
    if len(flat) <= _EXCERPT:
        return flat
    cut = re.sub(r"\\(?:x[0-9a-f]?|u[0-9a-f]{0,3})?$", "", flat[:_EXCERPT])   # never end on half an escape
    return cut.rstrip() + "… (" + copy["chars"].format(n=len(text)) + ")"


def _exact(value, limit: int = 0, start: int = 0) -> str:
    """A single-line value as stored: spaces kept, hidden characters and line breaks made visible."""
    text = _INVISIBLE.sub(_escape, str(value if value is not None else "")).replace("\n", "\\n")
    cut = text[start:start + limit] if limit else text[start:]
    return ("…" if start else "") + cut + ("…" if limit and len(text) > start + limit else "")


def _pair(old, new) -> tuple:
    """Old and new text cut to the same window, starting just before the first difference."""
    old, new = str(old if old is not None else ""), str(new)
    first = next((i for i, (a, b) in enumerate(zip(old, new)) if a != b), min(len(old), len(new)))
    start = max(0, first - 20) if max(len(old), len(new)) > _VALUE else 0
    return _exact(old, _VALUE, start), _exact(new, _VALUE, start)


def _repeats(copy: dict, recurring: bool, cap) -> str:
    """'yes (at most N runs)' or 'no', from the values that will be stored."""
    if not recurring:
        return copy["no"]
    limit = copy["max_runs"].format(n=cap) if str(cap or "0") not in ("", "0") else copy["unlimited"]
    return copy["yes"] + " (" + limit + ")"


def _days(copy: dict, weekdays) -> str:
    names = _DAYS[copy["lang"]]
    return ", ".join(names[d - 1] for d in sorted(weekdays)) if weekdays else copy["every_day"]


# ---------------------------------------------------------------------------
# one renderer per operation
# ---------------------------------------------------------------------------

def _access_text(copy: dict, value) -> str:
    """What a stored or proposed access declaration means, for a person."""
    import solar_state

    if value in (None, ""):
        return copy["access_none"]
    try:
        policy = solar_state.parse_access_policy(value)
    except solar_state.FormatError:
        return _line(value, _VALUE)
    text = copy["access_write" if policy["mode"] == "write" else "access_read"] + ": " + (
        ", ".join(_line(path) for path in policy["scopes"]) or "—")
    if policy["resources"]:
        text += "; " + copy["access_resources"] + ": " + ", ".join(policy["resources"])
    return _line(text, 2 * _VALUE)


def _archive(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["archive_head"], [(copy["reason"], _line(args["reason"]))], notes)
    status = facts["status"]
    if status == "active":
        effect = copy["archive_active"]
    elif status == "archived":
        effect = copy["archive_done"]
    elif status == "queued":
        effect = copy["archive_queued_rec" if facts["recurring"] else "archive_queued"]
    else:
        effect = copy["archive_plain"]
    rows = [(copy["task"], _line(facts["title"], _VALUE)), (copy["reason"], _line(args["reason"])),
            (copy["effect"], effect)]
    return _head(copy, copy["archive_head"], rows, notes, [copy["archive_guard"]])


# A review that names no model runs with the one the client CLI has already chosen.
_NO_MODEL = "client default"


def _review_rows(copy, spec):
    rows = []
    for key in ("profile", "model", "repository", "commit"):
        if spec.get(key):
            rows.append((key, _line(spec[key], 1000 if key == "repository" else _VALUE)))
        elif key == "model" and "profile" in spec:
            rows.append((key, _NO_MODEL))
    for child in spec.get("reviews", []):
        rows.append(("review", _line(child["title"] + ": " + child["provider"] + " / " + (child.get("model") or _NO_MODEL), _VALUE)))
        rows.append((copy["instructions"], _excerpt(copy, child["instructions"])))
        for key in ("repository", "commit"):
            if child.get(key):
                rows.append((key, _line(child[key], 1000)))
    return rows


def _ask_rows(spec, copy):
    """A question names the folder the client starts in and the model, plus the one-line limit of the request."""
    if spec is None:
        return []
    rows = [("profile", "ask_readonly_v1"), ("folder", _line(spec.get("folder") or "workspace", 1000)),
            ("model", _line(spec["model"], _VALUE) if spec.get("model") else _NO_MODEL)]
    rows.append(("note", _line(copy["ask_note"], 2 * _VALUE)))
    return rows


def _zone_text(copy, got) -> str:
    text = f"{got['zone']} ({copy['zone_note']})"
    if len(got["paths"]) > 1:
        text += ": " + "; ".join(f"{item['path']} → {item['zone']}" for item in got["paths"])
    return _line(text, 2 * _VALUE)


def _derived_ask(args):
    """A declared read with a client and a prompt is the same question as `ask: {}`, unless it revises a
    task that was not a question (the executor decides that with the same helper)."""
    import operations
    if not operations._is_derived_question(args):
        return None
    try:
        allowed = operations._derive_allowed(args)
    except Exception:  # noqa: BLE001 - cannot read the source: warn rather than stay silent
        allowed = True
    return {} if allowed else None


def _zone_rows(copy, args):
    """The zone of what the task declares, never presented as checked."""
    if not args.get("access_policy") and args.get("ask") is None:
        return []
    try:
        import operations
        got = operations._zone_report(args)
    except Exception:
        return []
    return [(copy["path_zone"], _zone_text(copy, got))] if got else []


def _stored_zone_rows(copy, values, folder):
    """The zone of a stored question: its declared paths, else the folder it starts in."""
    import solar_state
    try:
        import operations
        policy = solar_state.parse_access_policy(values.get("access_policy"))
        got = operations._zone_report_for((policy or {}).get("scopes") or [folder])
    except Exception:
        return []
    return [(copy["path_zone"], _zone_text(copy, got))] if got else []


def _state_home_text(copy: dict, skill, planet) -> str:
    """The folder the task may write to is the pair planet + skill: the same skill under another planet is another folder."""
    return copy["state_home_value"].format(skill=_line(str(skill), _VALUE),
                                           planet=_line(str(planet or "?"), _VALUE))


def _writing_policy_text(raw):
    """Show every bounded policy field, including full instructions; never excerpt consent."""
    import solar_state
    try:
        policy = solar_state.parse_subtask_policy(raw)
    except solar_state.FormatError:
        return _verbatim(str(raw))  # Keep corrupt policy visible; authorization validation still refuses it.
    if not isinstance(policy, dict) or policy.get("version") != 2:
        return None
    return _verbatim(json.dumps(policy, ensure_ascii=False, indent=2, sort_keys=True))


def _create(copy, args):
    rows = [(copy["task"], _line(args["title"], _VALUE))]
    notes = []
    source = args.get("revises_task_id")
    facts = _facts(source) if source else None
    if source:
        if facts and not facts.get("missing"):
            rows.append((copy["revision_of"], _line(facts["title"], _VALUE)))
        else:
            notes.append("missing" if facts else "unreadable")
    for key in ("object", "scope", "effect", "priority", "provider", "planet", "agent", "responsibility"):
        if key in args:
            rows.append((key, _line(args[key], _VALUE)))
    if "access_policy" in args:
        rows.append((copy["access"], _access_text(copy, dict(args["access_policy"], version=1))))
    inherited = (facts or {}).get("values") or {}
    policy = _writing_policy_text(args.get("subtask_policy", inherited.get("subtask_policy")))
    if policy:
        rows.append((copy["child_policy"], policy))
    home = args.get("state_home", inherited.get("state_home"))
    if home:
        rows.append((copy["state_home"], _state_home_text(copy, home, args.get("planet", inherited.get("planet")))))
    rows += _review_rows(copy, args.get("review") or args.get("review_batch") or {})
    rows += _ask_rows(args.get("ask") if args.get("ask") is not None else _derived_ask(args), copy)
    rows += _zone_rows(copy, args)
    rows.append((copy["instructions"], _excerpt(copy, args["instructions"])))
    rows.append((copy["effect"], copy["revise_effect" if source else "create_effect"]))
    return _head(copy, copy["revise_head" if source else "create_head"], rows, notes)


# Work bounds for the edit diff. It runs before the confirmation timer starts and while the server
# answers nothing else, so its cost must not depend on how repetitive the instructions are.
_DIFF_BUDGET = 10_000   # line pairs (after trimming) that may go through difflib; beyond: one block
_MATCH_ROWS = 128       # lines per side considered when pairing a removal with its addition
_MATCH_CHARS = 300      # characters compared at each end of a line


def _similar(a: str, b: str) -> float:
    """Common prefix plus common suffix as a share of the longer line; -1 when too little is shared.

    Only the first and last `_MATCH_CHARS` characters are compared, so the cost per pair is
    bounded whatever the line length. A long line needs 100 shared characters, a short one half
    (never fewer than 4).
    """
    longest = max(len(a), len(b), 1)
    head = len(os.path.commonprefix([a[:_MATCH_CHARS], b[:_MATCH_CHARS]]))
    room = max(min(len(a), len(b)) - head, 0)
    tail = min(len(os.path.commonprefix([a[-_MATCH_CHARS:][::-1], b[-_MATCH_CHARS:][::-1]])), room)
    return (head + tail) / longest if head + tail >= max(4, min(longest / 2, 100)) else -1.0


def _match(removed: list, added: list) -> dict:
    """removed index -> (added index, similarity) of the most similar line (one to one).

    A replaced block can hold unrelated inserted lines next to the edited one, so position alone
    mispairs them. The first `_MATCH_ROWS` lines of each side are scored (at most 128 x 128 cheap
    comparisons per block, and a block is itself bounded by `_DIFF_BUDGET`); an edited line
    further down than that is shown unpaired.
    """
    scored = sorted(((_similar(a, b), -k, -j) for k, a in enumerate(removed[:_MATCH_ROWS])
                     for j, b in enumerate(added[:_MATCH_ROWS])), reverse=True)
    match, taken = {}, set()
    for score, k, j in scored:
        if score >= 0 and -k not in match and -j not in taken:
            match[-k] = (-j, score)
            taken.add(-j)
    return match


def _blocks(old_rows: list, new_rows: list) -> list:
    """(removed, added) blocks of changed lines, in bounded time.

    Common leading and trailing lines are trimmed in linear time first, which settles the usual
    edit (a few lines changed in a long text) however repetitive the text is. What remains goes
    through difflib only while its size is small; otherwise it is one block.
    """
    head = 0
    while head < min(len(old_rows), len(new_rows)) and old_rows[head] == new_rows[head]:
        head += 1
    tail = 0
    while tail < min(len(old_rows), len(new_rows)) - head and old_rows[-1 - tail] == new_rows[-1 - tail]:
        tail += 1
    old_mid, new_mid = old_rows[head:len(old_rows) - tail], new_rows[head:len(new_rows) - tail]
    if not old_mid and not new_mid:
        return []
    if len(old_mid) * len(new_mid) > _DIFF_BUDGET:
        return [(old_mid, new_mid)]
    ops = difflib.SequenceMatcher(None, old_mid, new_mid, autojunk=False).get_opcodes()
    return [(old_mid[a1:a2], new_mid[b1:b2]) for tag, a1, a2, b1, b2 in ops if tag != "equal"]


def _diff_lines(copy, old: str, new: str) -> list:
    """Changed lines, the quota shared between removals and additions so neither side vanishes.

    Within each changed block a removal is paired with the most similar addition (see `_match`),
    so an inserted line does not shift the pairs, and edited lines are listed before pure
    insertions and deletions; a pair is cut to one window (see `_pair`), so a
    long line whose change lies far to the right shows the difference on both sides.
    """
    minus, plus = [], []          # (line, partner or None, similarity)
    for removed, added in _blocks(old.split("\n"), new.split("\n")):
        match = _match(removed, added)
        minus += [(row, added[match[k][0]] if k in match else None, match[k][1] if k in match else 0)
                  for k, row in enumerate(removed)]
        back = {j: (k, score) for k, (j, score) in match.items()}
        plus += [(row, removed[back[j][0]] if j in back else None, back[j][1] if j in back else 0)
                 for j, row in enumerate(added)]
    # Edited lines (those with a partner, the most similar first) come before pure insertions and
    # deletions.
    minus.sort(key=lambda entry: (entry[1] is None, -entry[2]))
    plus.sort(key=lambda entry: (entry[1] is None, -entry[2]))
    keep_minus = min(len(minus), max(_DIFF_LINES // 2, _DIFF_LINES - len(plus)))
    keep_plus = min(len(plus), _DIFF_LINES - keep_minus)
    out = []
    for row, partner, _score in minus[:keep_minus]:
        out.append("− " + (_pair(row, partner)[0] if partner is not None else _exact(row, _VALUE)))
    for row, partner, _score in plus[:keep_plus]:
        out.append("+ " + (_pair(partner, row)[1] if partner is not None else _exact(row, _VALUE)))
    if len(minus) + len(plus) > keep_minus + keep_plus:
        out.append("… " + copy["lines_changed"].format(n=len(minus) + len(plus)))
    return out


def _update(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["update_head"], [(copy["task"], None)], notes)
    lines = []
    material = False
    for key in ("title", "object", "scope", "effect", "priority", "provider", "planet", "agent", "responsibility"):
        if key not in args:
            continue
        old = facts[key] if key in ("object", "scope", "effect", "priority") else (
            facts["title"] if key == "title" else facts["values"].get(key))
        if (old or "") != args[key]:
            material = material or key != "title"
            before, after = _pair(old, args[key])
            lines.append(f"{key}: {before or copy['none']} → {after}")
    if "access_policy" in args:
        new_access = _access_text(copy, dict(args["access_policy"], version=1))
        if new_access != _access_text(copy, facts["values"].get("access_policy")):
            material = True
            lines.append(f"{copy['access']}: {_access_text(copy, facts['values'].get('access_policy'))} → {new_access}")
    if "subtask_policy" in args:
        before = _writing_policy_text(facts["values"].get("subtask_policy"))
        after = _writing_policy_text(args["subtask_policy"])
        if before != after:
            material = True
            lines.append(f"{copy['child_policy']}:\n{before or copy['none']}\n→\n{after or copy['none']}")
    old_home, old_planet = facts["values"].get("state_home") or "", facts["values"].get("planet") or ""
    new_home, new_planet = args.get("state_home", old_home), args.get("planet", old_planet)
    if (old_home, old_planet if old_home else "") != (new_home, new_planet if new_home else ""):
        material = True
        before = _state_home_text(copy, old_home, old_planet) if old_home else copy["none"]
        after = _state_home_text(copy, new_home, new_planet) if new_home else copy["none"]
        lines.append(f"{copy['state_home']}: {before} → {after}")
    if "instructions" in args and args["instructions"].rstrip() != facts["instructions"]:
        material = True
        lines.append(copy["instructions"] + ":")
        lines += ["  " + row for row in _diff_lines(copy, facts["instructions"], args["instructions"].rstrip())]
    status = facts["status"]
    if status == "active":
        effect = copy["edit_active"]
    elif status == "queued":
        # A queued task whose approval does not cover it goes to draft on any edit.
        effect = copy["update_queued_material" if material or facts["approval"] else "update_queued_rename"]
    elif status not in ("draft", "planned"):
        effect = copy["edit_closed"].format(status=status)
    else:
        effect = copy["update_planned" if status == "planned" else "update_draft"]
    rows = [(copy["task"], _line(facts["title"], _VALUE))]
    extra = [copy["changes"] + ":"] + ["  " + row if not row.startswith(" ") else row for row in lines] \
        if lines else [copy["changes"] + ": " + copy["no_diff"]]
    extra.append(f"{copy['effect']}: {effect}")
    return _head(copy, copy["update_head"], rows, notes, extra)


def _merged_schedule(stored: dict, args: dict):
    """(merged fields, plan): the same merge `_do_task_schedule` applies; plan_schedule may raise."""
    def old(key):
        return stored["schedule"].get(key)
    merged = dict(
        time=args.get("scheduled_time", old("time")),
        zone=args.get("scheduled_timezone", old("timezone")),
        recurring=args.get("recurring", bool(old("recurring"))),
        weekdays=args["scheduled_weekdays"] if "scheduled_weekdays" in args else list(old("weekdays") or []))
    plan = task_views.plan_schedule(time=merged["time"], weekdays=merged["weekdays"], zone=merged["zone"],
                                    recurring=merged["recurring"])
    return merged, plan


def _start_windows(windows):
    return "; ".join(
        f"{item['not_before'].replace('T', ' ', 1)} → {item['not_after'].replace('T', ' ', 1)}"
        for item in windows[:2]
    )


def _schedule(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["schedule_head"], [], notes)
    rows = [(copy["task"], _line(facts["title"], _VALUE))]
    extra = []
    try:
        merged, plan = _merged_schedule(facts, args)
        time = merged["time"] if merged["time"] not in (None, "now") else None
        if time:
            rows.append((copy["days"], _days(copy, merged["weekdays"])))
            rows.append((copy["time"], time))
            rows.append((copy["zone"], merged["zone"]))
        cap = args.get("recurring_max_runs", facts["values"].get("recurring_max_runs"))
        rows.append((copy["repeats"], _repeats(copy, merged["recurring"], cap)))
        if plan["start_windows"]:
            rows.append((copy["start_windows"], _start_windows(plan["start_windows"])))
        extra += [f"{copy['warn']}: {note}" for note in plan["notes"]]
    except OperationError as exc:
        extra.append(f"{copy['warn']}: {exc}")
    status = facts["status"]
    if status in ("draft", "planned"):
        effect = copy["schedule_effect"] + (" " + copy["schedule_planned"] if status == "planned" else "")
    elif status == "queued":
        effect = copy["update_queued_material"]
    else:
        effect = copy["edit_active"] if status == "active" else copy["edit_closed"].format(status=status)
    rows.append((copy["effect"], effect))
    return _head(copy, copy["schedule_head"], rows, notes, extra)


def _context_rows(copy: dict, facts: dict) -> list:
    """What a run would do, as stored: task, declared object/scope/effect, instructions, schedule, limits."""
    schedule = facts["schedule"]
    rows = [(copy["task"], _line(facts["title"], _VALUE)),
            (copy["object"], _line(facts["object"], _VALUE)), (copy["scope"], _line(facts["scope"], _VALUE)),
            (copy["declared"], _line(facts["effect"], _VALUE)),
            (copy["instructions"], _excerpt(copy, facts["instructions"]))]
    if facts.get("boundary") == "ambiguous":
        rows.append((copy["warn"], copy["boundary_warning"]))
    if schedule.get("time") and schedule["time"] != "now":
        rows.append((copy["time"], f"{_days(copy, schedule['weekdays'])} {schedule['time']} "
                                   f"({schedule.get('timezone') or '—'})"))
        if schedule.get("start_windows"):
            rows.append((copy["start_windows"], _start_windows(schedule["start_windows"])))
    # A local executor runs this command instead of a provider: what is approved includes it.
    values = facts.get("values") or {}
    if values.get("executor") and str(values["executor"]).lower() != "provider":
        rows.append((copy["executor"], _line(str(values["executor"]), _VALUE)))
        for key in ("local_command", "local_timeout"):
            if values.get(key):
                rows.append((copy[key], _line(str(values[key]), _VALUE)))
    rows.append((copy["access"], _access_text(copy, values.get("access_policy"))))
    policy = _writing_policy_text(values.get("subtask_policy"))
    if policy:
        rows.append((copy["child_policy"], policy))
    if values.get("state_home"):
        rows.append((copy["state_home"], _state_home_text(copy, values["state_home"], values.get("planet"))))
    try:
        manifest = json.loads(values.get("review_input_manifest") or "null")
        if values.get("execution_profile") == "ask_readonly_v1" and isinstance(manifest, dict):
            folder = json.loads(manifest["user_prompt"])["cwd"]
            rows += _ask_rows(dict(folder=folder, model=manifest.get("model")), copy)
            rows += _stored_zone_rows(copy, values, folder)
        elif values.get("execution_profile") and isinstance(manifest, dict):
            spec = dict(profile=values["execution_profile"], model=manifest.get("model"))
            user = json.loads(manifest["user_prompt"])
            spec.update({k:user[k] for k in ("repository", "commit") if k in user})
            rows += _review_rows(copy, spec)
        elif isinstance(manifest, dict) and "reviews" in manifest:
            children = []
            for entry in manifest["reviews"]:
                m = entry["manifest"]; u = json.loads(m["user_prompt"])
                children.append(dict(title=entry["key"],provider=m["provider"],model=m.get("model"),instructions=u["instructions"],
                                     repository=u.get("repository"),commit=u.get("commit")))
            rows += _review_rows(copy, dict(reviews=children))
    except (KeyError, ValueError, TypeError):
        rows.append((copy["warn"], copy["review_unreadable"]))
    if facts["recurring"]:
        rows.append((copy["repeats"], _repeats(copy, True, schedule.get("recurring_max_runs"))))
    return rows


def _approve(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["approve_head"], [], notes)
    effect = (copy["approve_effect"] + (" " + copy["approve_recurring"] if facts["recurring"] else "")) \
        if facts["status"] in ("draft", "planned") else copy["approve_refused"]
    return _head(copy, copy["approve_head"], _context_rows(copy, facts) + [(copy["effect"], effect)], notes)


def _authorize(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["authorize_head"], [], notes)
    effect = copy["authorize_effect"] if facts["status"] == "queued" else copy["authorize_refused"]
    return _head(copy, copy["authorize_head"], _context_rows(copy, facts) + [(copy["effect"], effect)], notes)


def _cancel(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["cancel_head_now"], [], notes)
    status = facts["status"]
    head = copy["cancel_head_req"] if status == "active" else copy["cancel_head_now"]
    effect = {"queued": copy["cancel_now"], "active": copy["cancel_req"]}.get(status, copy["cancel_refused"])
    return _head(copy, head, [(copy["task"], _line(facts["title"], _VALUE)), (copy["effect"], effect)], notes)


def _requeue(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["requeue_head"], [], notes)
    effect = copy["requeue_effect"] if facts["status"] == "error" else copy["requeue_refused"]
    return _head(copy, copy["requeue_head"], _context_rows(copy, facts) + [(copy["effect"], effect)], notes)


def _return_to_draft(copy, args):
    facts, notes = _stored(args)
    if not facts or facts.get("missing"):
        return _head(copy, copy["draft_head"], [], notes)
    effect = copy["draft_effect"] if facts["status"] in ("queued", "error") else copy["draft_refused"]
    return _head(copy, copy["draft_head"], _context_rows(copy, facts) + [(copy["effect"], effect)], notes)


def _telegram(copy, args):
    rows = [(copy["to"], _line(args["chat_id"]))]
    if args.get("parse_mode"):
        rows.append((copy["format"], copy["parse_mode"].format(mode=args["parse_mode"])))
    rows.append((copy["effect"], copy["send_effect"]))
    return _head(copy, copy["send_head"], rows, [], [copy["message"] + ":", _quote(_verbatim(args["text"]))])


def _applied_policy() -> dict | None:
    import solar_state

    try:
        with solar_state.read_session() as store:
            return store.async_policy()
    except Exception:  # noqa: BLE001 - the prompt must still appear
        return None


def _async_propose(copy, args):
    applied = _applied_policy() or {}
    kept = copy["async_kept"]
    providers = (", ".join(f"{item['provider']}: {item['limit']}" for item in args["provider_limits"]) or copy["none"]
                 if "provider_limits" in args else
                 (", ".join(f"{k}: {v}" for k, v in sorted((applied.get("provider_capacity") or {}).items()))
                  or copy["none"]) + " " + kept)
    wait = (copy["seconds"].format(n=args["exclusive_wait_seconds"]) if "exclusive_wait_seconds" in args
            else copy["seconds"].format(n=applied.get("exclusive_wait_seconds", 60)) + " " + kept)
    profiles = (", ".join(args["enabled_reader_profiles"]) or copy["none"]) if "enabled_reader_profiles" in args \
        else (", ".join(applied.get("enabled_reader_profiles") or []) or copy["none"]) + " " + kept
    rows = [(copy["async_capacity"], f"{applied.get('global_capacity', '?')} → {args['global_capacity']}"),
            (copy["async_providers"], providers), (copy["async_wait"], wait),
            (copy["async_profiles"], profiles), (copy["effect"], copy["async_propose_effect"])]
    return _head(copy, copy["async_propose_head"], rows, [])


def _async_apply(copy, args):
    import solar_state

    proposal = solar_state.read_proposal()
    document = proposal["document"] if isinstance(proposal["document"], dict) else {}
    applied = _applied_policy() or {}
    rows = [(copy["async_revision"], f"{applied.get('revision', '?')} → {args['revision']}"),
            (copy["async_capacity"], f"{applied.get('global_capacity', '?')} → {document.get('global_capacity', '?')}"),
            (copy["async_providers"], ", ".join(f"{k}: {v}" for k, v in sorted(
                (document.get("provider_capacity") or {}).items())) or copy["none"]),
            (copy["async_wait"], copy["seconds"].format(n=document.get("exclusive_wait_seconds", "?"))),
            (copy["async_profiles"], ", ".join(document.get("enabled_reader_profiles") or []) or copy["none"]),
            (copy["effect"], copy["async_apply_effect"])]
    notes = [] if document.get("revision") == args["revision"] else ["changed"]
    return _head(copy, copy["async_apply_head"], rows, notes)


# Defence in depth: a renderer that fails (or a future operation without one) must not print
# identifiers or versions; today only action.run and forced failures reach the fallback.
_INTERNAL = {"task_id", "expected_row_version", "approval_id", "revises_task_id"}


def _generic(copy, name, args):
    """Fallback: the operation name and the readable fields; identifiers and versions stay out."""
    rows = [(copy["operation"], name)] + [
        (key, _line(json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value, _VALUE))
        for key, value in args.items() if key not in _INTERNAL]
    return _head(copy, copy["generic_head"], rows, [])


def _task_instructions(task) -> str:
    """The stored instructions of a prepared task: its body without the generated title heading."""
    body = str(task.get("body") or "").strip()
    title = f"# {task['title']}"
    return body[len(title):].strip() if body.startswith(title) else body


def _continuation_resolve(copy, args):
    """Built from what is stored, never from caller prose: the outcome, the exact proposal digest, the
    task fingerprint and the expected revision are the ones the decision will be bound to."""
    import solar_state

    try:
        with solar_state.read_session() as store:
            snapshot = store.continuation_confirmation_snapshot(args)
            task, wait = snapshot["task"], snapshot["continuation"]
    except solar_state.ContinuationError as exc:
        raise OperationError(exc.code, str(exc)) from None
    except Exception:
        raise OperationError("continuation_confirmation_unavailable",
                             "The persisted decision presentation could not be verified; no form was issued.") from None
    if task is None or wait is None:
        raise OperationError("continuation_not_found", copy["continuation_missing"])
    values = task_views._values(task)
    approve = args["outcome"] == "approve"
    rows = [(copy["task"], _line(task["title"], _VALUE)),
            (copy["continuation_planet"], _line(values.get("planet"), _VALUE)),
            (copy["continuation_work"], _line(f"{wait['work_ref']} / {wait['step_id']}", _VALUE)),
            (copy["continuation_outcome"], copy["continuation_approve_word"] if approve else copy["continuation_reject_word"]),
            (copy["continuation_proposal"], _line(wait["proposal_ref"], _VALUE)),
            (copy["continuation_digest"], args["proposal_digest"]),
            (copy["continuation_fingerprint"], args["task_fingerprint"]),
            (copy["continuation_revision"], str(args["expected_revision"])),
            (copy["continuation_deadline"], _line(wait["claim_before"]) if wait["claim_before"] else None),
            (copy["continuation_object"], _line(task["object"], _VALUE)),
            (copy["continuation_scope"], _line(values.get("scope"), _VALUE)),
            (copy["continuation_task_effect"], _line(values.get("effect"), _VALUE)),
            (copy["instructions"], _excerpt(copy, _task_instructions(task))),
            (copy["effect"], copy["continuation_approve_effect" if approve else "continuation_reject_effect"])]
    notes = []
    if (args["proposal_digest"] != wait["proposal_digest"] or args["task_fingerprint"] != wait["task_fingerprint"]
            or args["expected_revision"] != wait["revision"]):
        raise OperationError("continuation_confirmation_mismatch", copy["continuation_mismatch"])
    return _head(copy, copy["continuation_head"], rows, notes)


RENDERERS = {"continuation.prepare": lambda copy, args: _generic(copy, "continuation.prepare", args),
             "continuation.resolve": _continuation_resolve, "task.archive": _archive, "task.create": _create, "task.update": _update,
             "task.schedule": _schedule, "task.approve": _approve, "task.authorize_run": _authorize, "task.cancel": _cancel,
             "task.requeue": _requeue, "task.return_to_draft": _return_to_draft,
             "async_execution.propose": _async_propose, "async_execution.apply": _async_apply,
             "telegram.send": _telegram}


def render(name: str, arguments: dict, *, seconds: int, lang: str | None = None) -> tuple[str, str]:
    """(message, localized checkbox title) for one validated operation. The continuation decision fails
    closed at every stage (renderer, language, checkbox, footer); other operations fall back to the plain
    argument list when their renderer fails."""
    decision = name == "continuation.resolve"
    try:
        lang = lang or language()
        copy = dict(COPY[lang], lang=lang)
        try:
            body = RENDERERS[name](copy, arguments) if name in RENDERERS else _generic(copy, name, arguments)
        except OperationError:
            if decision:
                raise
            body = _generic(copy, name, arguments)
        except Exception:  # noqa: BLE001 - never block the prompt; fall back to the plain argument list
            if decision:
                raise
            body = _generic(copy, name, arguments)
        title = copy["approve_title"]
        if decision and "outcome" in arguments:
            # The checkbox confirms the displayed outcome, not a generic action.
            title = copy["continuation_checkbox_approve" if arguments["outcome"] == "approve"
                         else "continuation_checkbox_reject"]
        return body + "\n\n" + copy["footer"].format(seconds=seconds), title
    except OperationError:
        raise
    except Exception:
        if not decision:
            raise
        raise OperationError("continuation_confirmation_unavailable",
                             "The exact decision form could not be rendered; no form was issued.") from None
