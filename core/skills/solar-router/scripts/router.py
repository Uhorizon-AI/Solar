"""
solar-router core — provider-agnostic routing logic.

Exposes route(raw: str) -> dict and route_stream(raw: str) -> generator.
The thin run_router.py entrypoint handles stdin/stdout/exit.

Architecture: thin dispatcher + decision extraction.
- Each CLI loads repo context from cwd=SOLAR_WORKSPACE (CLAUDE.md, profile.md, MEMORY.md).
- The router injects conversation continuity: rolling <solar_summary> plus recent turns
  from <runtime root>/router/conversations/<id>.jsonl (SOLAR_ROUTER_CONTEXT_TURNS).
- For mode=auto and channels telegram/n8n, the model emits <solar_decision> tags;
  the router parses them into decision.kind for transport consumers.
"""
import datetime
import json
import os
import shlex
import sqlite3
import pathlib
import re
import subprocess
import sys
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
_PATHS_SCRIPTS = _SCRIPTS_DIR.parent.parent / "solar-paths" / "scripts"
_STATE_SCRIPTS = _SCRIPTS_DIR.parent.parent / "solar-state" / "scripts"
if str(_PATHS_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_PATHS_SCRIPTS))
if str(_STATE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_STATE_SCRIPTS))
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from providers import PROVIDERS  # noqa: E402
import solar_runtime  # noqa: E402
from state_home import resolve_state_home, StateHomeError  # noqa: E402
import solar_state  # noqa: E402
from solar_paths import resolve_solar_paths, resolve_under_home as _resolve_under_home  # noqa: E402

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SUPPORTED_PROVIDERS = set(PROVIDERS.keys())
VALID_MODES = {"auto", "direct_only", "async_only"}
VALID_CHANNELS = {"telegram", "n8n", "app", "async-task", "other"}

SOLAR_WORKSPACE, SOLAR_ROOT = resolve_solar_paths()

DEFAULT_CONTEXT_TURNS = 12
MAX_CONTEXT_TURNS_CAP = 100


def parse_context_turns(raw: Optional[str] = None) -> int:
    """Parse SOLAR_ROUTER_CONTEXT_TURNS safely.

    Invalid, empty, non-numeric, zero, or negative values fall back to the
    default. Values above MAX_CONTEXT_TURNS_CAP are clamped.
    """
    if raw is None:
        raw = os.getenv("SOLAR_ROUTER_CONTEXT_TURNS") or os.getenv("SOLAR_CONTEXT_TURNS")
    if raw is None or not str(raw).strip():
        return DEFAULT_CONTEXT_TURNS
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_CONTEXT_TURNS
    if value < 1:
        return DEFAULT_CONTEXT_TURNS
    return min(value, MAX_CONTEXT_TURNS_CAP)


MAX_CONTEXT_TURNS = parse_context_turns()

_raw_runtime_dir = (
    os.getenv("SOLAR_ROUTER_RUNTIME_DIR")
    or os.getenv("SOLAR_RUNTIME_DIR")
    or ""
)
if _raw_runtime_dir:
    _runtime_path = pathlib.Path(_raw_runtime_dir)
    RUNTIME_ROOT = (
        _runtime_path if _runtime_path.is_absolute() else SOLAR_WORKSPACE / _runtime_path
    )
else:
    # Machine state lives outside the workspace. No fallback to sun/runtime.
    RUNTIME_ROOT = solar_runtime.runtime_dir("router")

_raw_system_prompt_file = (
    os.getenv("SOLAR_ROUTER_SYSTEM_PROMPT_FILE")
    or os.getenv("SOLAR_SYSTEM_PROMPT_FILE")
    or "core/skills/solar-router/assets/system_prompt.md"
)
_system_prompt_path = pathlib.Path(_raw_system_prompt_file)
SYSTEM_PROMPT_FILE = (
    _system_prompt_path
    if _system_prompt_path.is_absolute()
    else _resolve_under_home(str(_system_prompt_path))
)

RE_SOLAR_DECISION = re.compile(
    r"<solar_decision>\s*([a-z_]+)\s*</solar_decision>",
    re.IGNORECASE | re.DOTALL,
)
RE_SOLAR_SUMMARY = re.compile(
    r"<solar_summary>.*?</solar_summary>",
    re.IGNORECASE | re.DOTALL,
)
RE_SOLAR_SUMMARY_CAPTURE = re.compile(
    r"<solar_summary>(.*?)</solar_summary>",
    re.IGNORECASE | re.DOTALL,
)


# ---------------------------------------------------------------------------
# Conversation persistence
# ---------------------------------------------------------------------------

def sanitize_id(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", value.strip())
    return cleaned[:120] if cleaned else "unknown"


def conversation_key(session_id: str, user_id: str) -> str:
    """Continuity is per session (channel:conversation_id), not per person.

    user_id is only a fallback for callers that send no session_id.
    """
    return session_id or user_id or "default"


def conversation_file(conversation_id: str) -> pathlib.Path:
    return RUNTIME_ROOT / "conversations" / f"{sanitize_id(conversation_id)}.jsonl"


def summary_file(conversation_id: str) -> pathlib.Path:
    return RUNTIME_ROOT / "conversations" / f"{sanitize_id(conversation_id)}-summary.txt"


def load_summary(conversation_id: str) -> Optional[str]:
    path = summary_file(conversation_id)
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        return text if text else None
    return None


def save_summary(conversation_id: str, summary: str) -> None:
    path = summary_file(conversation_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(summary.strip(), encoding="utf-8")


def continuity_root() -> pathlib.Path:
    # Same record continuity_cli, the console and work_status read. No fallback
    # to sun/runtime: that path kept a second, diverging copy.
    return solar_runtime.runtime_dir("continuity")


def continuity_active_path() -> pathlib.Path:
    return continuity_root() / "active.json"


def empty_continuity(channel: str = "") -> Dict[str, Any]:
    return {
        "intention_id": "",
        "active_task": "",
        "decisions": [],
        "completed_actions": [],
        "pending": [],
        "constraints": [],
        "next_owner": "",
        "updated_at": "",
        "channels_seen": [channel] if channel else [],
    }


def _report_adoption_failure(exc: OSError) -> None:
    # A turn never fails over a 600-byte record: leave a trace and retry next turn.
    detail = f"{type(exc).__name__}: {exc}"
    print(f"[router] continuity adoption failed: {detail}", file=sys.stderr)
    try:
        audit_log("continuity", "continuity_adoption_failed", error=detail)
    except OSError:
        pass


def adopt_legacy_continuity() -> str:
    """Bring over the record older routers kept under sun/runtime."""
    failure: Optional[OSError] = None
    with solar_state.session() as store:
        try:
            result = store.continuity_adopt_legacy(SOLAR_WORKSPACE)
        except OSError as exc:
            failure = exc
            result = "failed"
    if failure is not None:
        _report_adoption_failure(failure)
    return result


def load_continuity() -> Optional[Dict[str, Any]]:
    adopt_legacy_continuity()
    try:
        with solar_state.session() as store:
            data = store.continuity_get()
    except solar_state.StateError:
        raise
    return data if isinstance(data, dict) else None


def format_continuity_block(data: Dict[str, Any]) -> str:
    lines = [
        "Cross-channel continuity (canonical intention — prefer this over re-onboarding):",
        f"- intention_id: {data.get('intention_id') or '(none)'}",
        f"- active_task: {data.get('active_task') or '(none)'}",
        f"- next_owner: {data.get('next_owner') or '(unset)'}",
        f"- updated_at: {data.get('updated_at') or '(unknown)'}",
    ]
    for key, label in (
        ("decisions", "decisions"),
        ("completed_actions", "completed"),
        ("pending", "pending"),
        ("constraints", "constraints"),
    ):
        items = data.get(key) or []
        if isinstance(items, list) and items:
            lines.append(f"- {label}: " + "; ".join(str(x) for x in items[:8]))
    channels = data.get("channels_seen") or []
    if isinstance(channels, list) and channels:
        lines.append("- channels_seen: " + ", ".join(str(c) for c in channels[-6:]))
    lines.append(
        "Before acting: decide if the new message replaces, extends, or only queries this work. "
        "Last explicit instruction wins over incompatible prior context. "
        "Check for duplicates before creating tasks/events/messages/artifacts. "
        "Do not put secrets in continuity."
    )
    return "\n".join(lines)


def touch_continuity_channel(channel: str) -> None:
    """Record that a channel touched the active intention."""
    def change(current: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        data = current if isinstance(current, dict) else empty_continuity(channel)
        seen = data.get("channels_seen")
        if not isinstance(seen, list):
            seen = []
        if channel and channel not in seen:
            seen.append(channel)
        data["channels_seen"] = seen[-12:]
        data["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return data

    adopt_legacy_continuity()
    with solar_state.session() as store:
        store.continuity_update(change)


def maybe_update_continuity_from_summary(summary: str, channel: str) -> None:
    """Light-touch sync: keep active_task text from rolling summary when empty/stale."""
    def change(current: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        data = current if isinstance(current, dict) else empty_continuity(channel)
        compact = " ".join(summary.strip().split())
        if compact and (not data.get("active_task") or len(str(data.get("active_task"))) < 8):
            data["active_task"] = compact[:280]
        seen = data.get("channels_seen")
        if not isinstance(seen, list):
            seen = []
        if channel and channel not in seen:
            seen.append(channel)
        data["channels_seen"] = seen[-12:]
        data["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return data

    adopt_legacy_continuity()
    with solar_state.session() as store:
        store.continuity_update(change)


def read_system_prompt() -> str:
    if not SYSTEM_PROMPT_FILE.exists():
        return (
            "You are Solar, a practical AI assistant. Keep continuity with previous"
            " conversation turns and answer with clear, useful output."
        )
    return SYSTEM_PROMPT_FILE.read_text(encoding="utf-8").strip()


def load_recent_messages(path: pathlib.Path) -> List[Dict[str, str]]:
    """Load the last SOLAR_ROUTER_CONTEXT_TURNS user/assistant pairs from JSONL."""
    if not path.exists():
        return []
    items: List[Dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        role = str(record.get("role", "")).strip().lower()
        text = str(record.get("text", "")).strip()
        if role == "assistant" and text:
            text = strip_solar_metadata(text) or text
        if role in {"user", "assistant"} and text:
            items.append({"role": role, "text": text})
    keep = MAX_CONTEXT_TURNS * 2
    return items[-keep:] if keep > 0 else items


def conversation_context(
    conversation_id: str, conv_path: pathlib.Path
) -> Tuple[Optional[str], List[Dict[str, str]]]:
    """Return (rolling summary, recent messages) for prompt injection.

    When a summary exists, only the last two raw turns are attached as a
    supplement so the immediate prior exchange is never lost.
    """
    summary = load_summary(conversation_id)
    recent_all = load_recent_messages(conv_path)
    recent = recent_all[-4:] if summary else recent_all
    return summary, recent


def append_message(path: pathlib.Path, role: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"role": role, "text": text}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=True) + "\n")


# Interactive replies run with no task identity, so no token attempt can be bound; say so in the audit.
UNMETERED_INTERACTIVE = dict(token_measurement="not_measurable", token_measurement_reason="interactive_route_no_task")


def audit_log(router_id: str, event: str, **kwargs: Any) -> None:
    row = {
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "event": event,
        "router_id": router_id,
        **kwargs,
    }
    with solar_state.session() as store:
        store.audit_append(row)


# ---------------------------------------------------------------------------
# Tags (decision extraction)
# ---------------------------------------------------------------------------

def strip_solar_metadata(ai_output: str) -> str:
    """Remove <solar_decision> and <solar_summary> blocks for user-facing reply_text."""
    text = RE_SOLAR_DECISION.sub("", ai_output)
    text = RE_SOLAR_SUMMARY.sub("", text)
    return text.strip()


def extract_summary_from_output(raw_output: str) -> Optional[str]:
    """Extract the rolling summary from the model's <solar_summary> tag."""
    text = (raw_output or "").strip()
    if not text:
        return None
    match = RE_SOLAR_SUMMARY_CAPTURE.search(text)
    if match:
        return match.group(1).strip() or None
    return None


def extract_tag_decision_kind(ai_output: str) -> Optional[str]:
    m = RE_SOLAR_DECISION.search(ai_output)
    if not m:
        return None
    return m.group(1).lower()


GATEWAY_ASYNC_CHANNELS = frozenset({"telegram", "n8n", "app"})
GATEWAY_ASYNC_ACK = (
    "On it. I'll let you know here when it's done."
)
GATEWAY_ASYNC_ACK_NO_NOTIFY = (
    "The task is queued, but automatic notification could not be enabled. "
    "Check its status in async-tasks; do not expect a notification."
)
ASYNC_CREATE_FAILED_SUFFIX = (
    "\n\n[Warning: could not create the async task; answer kept as direct reply.]"
)
ASYNC_SCOPE_APPROVAL_SUFFIX = (
    "\n\nI created draft `{task_id}` without queueing it: structured object/scope/effect "
    "are missing. Declare them or approve queueing explicitly."
)
N8N_AUTO_QUEUE_DISABLED_REPLY = "I can't take long tasks right now."
TASK_NOT_QUEUED_REPLY = (
    "I couldn't queue the task. Check async-tasks; do not expect a notification."
)

RE_ASYNC_SCOPE_TAG = re.compile(
    r"<(object|scope|effect)>\s*(.*?)\s*</\1>",
    re.IGNORECASE | re.DOTALL,
)
RE_ASYNC_SCOPE_FIELD = re.compile(
    r"(?im)^\s*[-*]?\s*(object|scope|effect)\s*:\s*(.+?)\s*$",
)


def extract_async_scope(ai_output: str) -> Dict[str, str]:
    """Extract object/scope/effect declarations for gateway auto-queue.

    Only the AI output counts: user text stating "scope: …" must not by itself
    unlock auto-queue (prepare ≠ queue).
    """
    blob = strip_solar_metadata(ai_output or "")
    found: Dict[str, str] = {}
    for match in RE_ASYNC_SCOPE_TAG.finditer(blob):
        key = match.group(1).lower()
        value = " ".join(match.group(2).split()).strip()
        if value:
            found[key] = value
    for match in RE_ASYNC_SCOPE_FIELD.finditer(blob):
        key = match.group(1).lower()
        value = " ".join(match.group(2).split()).strip()
        if value and key not in found:
            found[key] = value
    return found


def async_scope_complete(scope: Dict[str, str]) -> bool:
    return all(str(scope.get(key) or "").strip() for key in ("object", "scope", "effect"))


def material_audit_fields(
    *,
    text: str,
    channel: str,
    mode: str,
    decision: Dict[str, Any],
    jit_context: Optional[Dict[str, Any]] = None,
    scope: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """§10 minimum evidence fields for material router actions."""
    kind = decision.get("kind")
    task_id = decision.get("task_id")
    queued = bool(decision.get("queued"))
    if kind == "async_draft_created" and task_id and queued:
        authority = "a2_scoped_ack"
    elif kind == "async_draft_created" and task_id:
        authority = "a1_prepare_draft"
    elif kind == "direct_reply":
        authority = "a0_a1_in_turn"
    else:
        authority = "unclassified"
    agent = "solar-router"
    if jit_context:
        agent = (
            jit_context.get("agent_name")
            or jit_context.get("agent_path")
            or agent
        )
    systems = [f"channel:{channel}", "solar-router"]
    if task_id:
        systems.append("solar-async-tasks")
    return {
        "intention": (text or "").strip()[:500],
        "authority": authority,
        "agent": agent,
        "systems": systems,
        "result": {
            "decision_kind": kind,
            "task_id": task_id,
            "queued": queued,
            "approval_required": bool(decision.get("approval_required")),
        },
        "validation": {
            "mode": mode,
            "async_scope": scope or {},
            "async_scope_complete": async_scope_complete(scope or {}),
        },
    }


def async_tasks_enabled() -> bool:
    raw = os.getenv("SOLAR_SYSTEM_FEATURES", "")
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return "async-tasks" in parts


def n8n_auto_queue_enabled() -> bool:
    raw = (os.getenv("SOLAR_N8N_AUTO_QUEUE") or "").strip().lower()
    if raw in ("false", "0", "no"):
        return False
    return True


def origin_from_metadata(
    metadata: Optional[Dict[str, Any]],
    request_id: str,
) -> Dict[str, str]:
    meta = metadata or {}
    chat_id = str(meta.get("origin_chat_id") or meta.get("chat_id") or "").strip()
    channel = str(meta.get("origin_channel") or "telegram").strip() or "telegram"
    origin_request_id = str(meta.get("origin_request_id") or request_id or "").strip()
    return {
        "channel": channel,
        "chat_id": chat_id,
        "request_id": origin_request_id,
    }


def task_runtime_status(task_id: str) -> Optional[str]:
    """The status column. Refuses when the runtime format is not sqlite."""
    tid = str(task_id or "").strip()
    if not tid:
        return None
    with solar_state.session() as store:
        return store.task_status(tid)


def task_runtime_is_queued(task_id: str) -> bool:
    status = task_runtime_status(task_id)
    return status in ("queued", "active")


def _gateway_object_section(scope: Optional[Dict[str, str]]) -> str:
    """Restate the scope the router already accepted for this request.

    The router validates object/scope/effect before queueing, but the executor
    never saw them: it only got the raw user text, so a request naming one
    artifact could be carried out on another. The frontmatter copy is for
    checking; this one is what the executor reads.
    """
    scope = scope or {}
    obj = " ".join(str(scope.get("object") or "").split())
    bounds = " ".join(str(scope.get("scope") or "").split())
    effect = " ".join(str(scope.get("effect") or "").split())
    if not (obj or bounds or effect):
        return (
            "## Object\n"
            "- not declared for this request.\n"
            "Name the artifact you act on in your delivery, and ask before "
            "acting on anything the request does not name.\n\n"
        )
    return (
        "## Object\n"
        f"- object: {obj or 'not declared'}\n"
        f"- scope: {bounds or 'not declared'}\n"
        f"- effect: {effect or 'not declared'}\n"
        "Act on this object and only on this object. If it cannot be resolved "
        "(it does not exist, it is ambiguous, or the work points elsewhere), "
        "stop and return a concrete question instead of working on a "
        "substitute.\n\n"
    )


DELIVERY_INSTRUCTION = (
    "6. End your reply with a `<delivery>` block:\n"
    "   ```\n"
    "   <delivery>\n"
    "   ...\n"
    "   </delivery>\n"
    "   ```\n"
    "   What is inside is the whole message the user reads on their phone, so "
    "write it the way a colleague who did the work would: plain prose in the "
    "language of the user request, saying what you did and what it means for "
    "them. No labels, no template, no headings. Use bullets when you are "
    "listing things the user has to weigh or decide: buried in a sentence they "
    "get skimmed past. Being clear matters more than being short, so take the "
    "room the work needs and no more.\n"
    "   Name the artifact you acted on, and close with the evidence. When a "
    "link the user can open from this channel exists, give that link: it is "
    "the only evidence they can follow from a phone. When it does not, give a "
    "verifiable reference instead, a relative path or a stable id, and name "
    "the system it lives in, so it can be checked later from a machine. Either "
    "way the evidence is something they can go to; a sentence describing where "
    "the detail lives is not evidence. Do not repeat in the closing line what "
    "you already said in the opening one.\n"
    "   Write about the user's problem, not about your own run. Tooling that "
    "failed on your side belongs in the delivery only when it changed the "
    "answer or left part of the work unverified; say which part, not which "
    "tool.\n"
    "   Raise a decision only when there really is one, and say what you "
    "recommend. Stay under 1200 characters and well under it when the work "
    "allows: what is over that gets cut, and the budget is a ceiling, never a "
    "target. The full account belongs in your reply above the block, not "
    "inside it.\n"
)


def _gateway_task_body(
    user_text: str, channel: str, scope: Optional[Dict[str, str]] = None
) -> str:
    """Worker prompt for a gateway-originated parent task.

    This file already has origin metadata and notify_when. Children are created
    by the worker from a <subtasks> declaration, never by the provider: its
    sandbox cannot write into the task queue, and the children it creates must
    not notify. Follow solar-async-tasks task-with-subtasks.md.
    """
    return (
        f"## Origin\n"
        f"- channel: {channel}\n"
        f"- mode: fulfill user request asynchronously\n"
        f"- this task is the **parent**. Completion notify is already on this file.\n\n"
        f"{_gateway_object_section(scope)}"
        f"## User request\n\n"
        f"{user_text.strip()}\n\n"
        f"## Instructions\n"
        f"Follow `core/skills/solar-async-tasks/references/task-with-subtasks.md`.\n"
        f"Only declare children already covered by an approved bounded `subtask_policy` "
        f"and immutable review envelopes. Without that approval, return a preparation "
        f"request instead of declaring a batch. Independence does not grant concurrency.\n"
        f"1. If this is execution 1 and the work needs approved children: **declare** them and "
        f"stop. Close your reply with a `<subtasks>` block holding a JSON list:\n"
        f"   ```\n"
        f"   <subtasks>\n"
        f"   [\n"
        f"     {{\"title\": \"...\", \"body\": \"...\", \"provider\": \"claude\"}},\n"
        f"     {{\"title\": \"...\", \"body\": \"...\"}}\n"
        f"   ]\n"
        f"   </subtasks>\n"
        f"   ```\n"
        f"   `title` and `body` are required, `provider` is optional "
        f"and must match the approved Claude review envelope. No other "
        f"key is accepted, and at most 5 children: anything else rejects the whole "
        f"block and fails this task. Do **not** run `create.sh` and do **not** write "
        f"into the task queue — the worker creates the children, waits for them, and "
        f"hands you their results.\n"
        f"2. If this is execution 2 (the children's results are in this task under "
        f"`## Subtask results`, or no children were needed): synthesize, write declared "
        f"artifacts, and add `## Result`. Do not declare subtasks again. Only this "
        f"parent notifies the origin chat.\n"
        f"3. Prefer read/analysis and writing declared deliverable paths under the Solar "
        f"workspace. A path that starts with `core/` belongs to the framework, which lives "
        f"at `$SOLAR_ROOT` and is not inside the workspace: resolve it there.\n"
        f"4. The gateway already acknowledged the user for starting this work. Proceed with "
        f"in-scope read/analysis and declared artifact writes without asking to re-activate "
        f"or re-queue the task.\n"
        f"5. Still require explicit approval before external sends, destructive deletes, "
        f"credential access, irreversible actions, or anything outside the declared task "
        f"scope (solar-async-tasks execution-consent / Validation Gate).\n"
        f"{DELIVERY_INSTRUCTION}"
    )


def _quoted(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def create_async_draft(
    user_text: str,
    ai_output: str,
    request_id: str,
    *,
    channel: str = "other",
    queue: bool = False,
    notify: bool = False,
    origin_channel: Optional[str] = None,
    origin_chat_id: Optional[str] = None,
    origin_request_id: Optional[str] = None,
    scope: Optional[Dict[str, str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Create an async task in solar-state.

    Returns `(task_id, warning)`.
    - `task_id` is None when creation failed, including when the runtime format
      is not sqlite.
    - `warning` is set when `notify=True` but `notify_when: completed,failed` could not
      be stored. Callers must surface that warning so the user is not promised
      a completion ping.
    """
    title = (user_text.strip() or "async task")[:120]
    channel_l = (channel or "other").strip().lower()
    created = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    fields = [
        ("title", _quoted(title)),
        ("created", _quoted(created)),
        ("priority", "normal"),
    ]
    if queue:
        inner = _gateway_task_body(user_text, channel_l, scope)
        body = f"\n# {title}\n\n{inner}"
        fields.append(("scheduled_time", _quoted("now")))
        fields.append(("recurring", "false"))
        origin_ch = (origin_channel or "").strip()
        origin_chat = (origin_chat_id or "").strip()
        origin_rid = (origin_request_id or request_id or "").strip()
        scope_meta = scope or {}
        for key, value in (
            ("origin_channel", origin_ch),
            ("origin_chat_id", origin_chat),
            ("origin_request_id", origin_rid),
        ):
            if value:
                fields.append((key, _quoted(value)))
        for key in ("object", "scope", "effect"):
            value = " ".join(str(scope_meta.get(key) or "").split())
            if value:
                fields.append((key, _quoted(value)))
        fields.append(("delivery_expected", "true"))
        if origin_ch or origin_chat or origin_rid:
            fields.append(("notify_when", "completed,failed"))
        status = "queued"
    else:
        desc = (strip_solar_metadata(ai_output) or ai_output or user_text).strip()[:8000]
        body = f"\n# {title}\n\n{desc}\n"
        status = "draft"
    try:
        with solar_state.session() as store:
            task_id = store.task_create(fields, body, status=status)
            if notify:
                try:
                    store.task_set(task_id, "notify_when", "completed,failed")
                except solar_state.StateError:
                    return task_id, "notify_failed"
    except solar_state.StateError:
        return None, None
    if not notify:
        return task_id, None
    return task_id, None


def gateway_async_reply(
    task_id: Optional[str],
    *,
    notify_warning: Optional[str] = None,
) -> str:
    """Always return a canonical gateway ACK (ignore model prose).

    When notify could not be configured, do not promise a completion ping.
    """
    if notify_warning:
        parts = [GATEWAY_ASYNC_ACK_NO_NOTIFY]
        if task_id:
            parts.append(f"(Task: {task_id})")
        parts.append(f"[Detail: {notify_warning}]")
        return "\n\n".join(parts)
    parts = [GATEWAY_ASYNC_ACK]
    if task_id:
        parts.append(f"(Task: {task_id})")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# JIT Context Resolution
# ---------------------------------------------------------------------------

def resolve_jit_context(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve agent context for this call.

    - Agent file found  → return its repo-relative path; CLI reads it from SOLAR_WORKSPACE.
    - Agent not found   → generate role inline (JIT, ephemeral — no file written).
    Skills/commands are discovered naturally by the CLI from SOLAR_WORKSPACE.
    """
    agent_name = metadata.get("agent")
    planet = metadata.get("planet")

    if not agent_name:
        return {"agent_name": None, "planet": planet, "jit_generated": False, "agent_path": None, "agent_content": None}

    candidates: List[pathlib.Path] = []
    if planet:
        candidates.append(SOLAR_WORKSPACE / f"planets/{planet}/agents/{agent_name}.md")
    candidates.append(_resolve_under_home(f"core/agents/{agent_name}.md"))

    for path in candidates:
        if path.exists():
            return {
                "agent_name": agent_name,
                "planet": planet,
                "jit_generated": False,
                "agent_path": str(path.relative_to(SOLAR_WORKSPACE)),
                "agent_content": None,
            }

    # Not found → JIT inline (ephemeral, not persisted)
    jit_content = (
        f"# Role: {agent_name}\n"
        f"You are a specialized agent for tasks related to {agent_name}. "
        f"Apply domain expertise for the task requested. "
        f"Discover available skills and commands from the Solar repository."
    )
    return {
        "agent_name": agent_name,
        "planet": planet,
        "jit_generated": True,
        "agent_path": None,
        "agent_content": jit_content,
    }


def resolve_decision(
    mode: str,
    channel: str,
    ai_output: str,
    user_text: str,
    request_id: str,
    origin: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[str, Any], str]:
    """
    Compute v3 decision dict and user-facing reply_text (tags stripped).

    For gateway channels (telegram/n8n), `async_draft_created` may auto-queue
    only when object/scope/effect are structurally declared. Otherwise the draft
    is kept and approval is requested (prepare ≠ queue).
    """
    mode_l = mode.strip().lower()
    channel_l = channel.strip().lower()
    stripped = strip_solar_metadata(ai_output)
    fallback_reply = stripped if stripped else ai_output.strip()
    scope = extract_async_scope(ai_output)
    scope_ok = async_scope_complete(scope)
    origin = origin or {}
    origin_kwargs = {
        "origin_channel": origin.get("channel") or "",
        "origin_chat_id": origin.get("chat_id") or "",
        "origin_request_id": origin.get("request_id") or request_id,
    }

    def _n8n_long_disabled() -> bool:
        return channel_l == "n8n" and not n8n_auto_queue_enabled()

    def _decision(
        kind: str,
        *,
        task_id: Optional[str] = None,
        priority: Optional[str] = None,
        queued: bool = False,
        approval_required: bool = False,
    ) -> Dict[str, Any]:
        return {
            "kind": kind,
            "task_id": task_id,
            "priority_suggested": priority,
            "queued": queued,
            "approval_required": approval_required,
            "async_scope": scope,
        }

    if mode_l == "direct_only":
        return _decision("direct_reply"), fallback_reply

    if mode_l == "async_only":
        if not async_tasks_enabled():
            return _decision("direct_reply"), fallback_reply
        if _n8n_long_disabled():
            return _decision("direct_reply"), N8N_AUTO_QUEUE_DISABLED_REPLY
        want_gateway_queue = channel_l in GATEWAY_ASYNC_CHANNELS
        do_queue = want_gateway_queue and scope_ok
        task_id, notify_warning = create_async_draft(
            user_text,
            ai_output,
            request_id,
            channel=channel_l,
            queue=do_queue,
            notify=do_queue,
            scope=scope,
            **origin_kwargs,
        )
        if not task_id:
            return (
                _decision("direct_reply"),
                fallback_reply + ASYNC_CREATE_FAILED_SUFFIX,
            )
        if do_queue:
            if not task_runtime_is_queued(task_id):
                return (
                    _decision(
                        "async_draft_created",
                        task_id=task_id,
                        queued=False,
                        approval_required=True,
                    ),
                    TASK_NOT_QUEUED_REPLY,
                )
            reply = gateway_async_reply(task_id, notify_warning=notify_warning)
        elif want_gateway_queue:
            reply = fallback_reply + ASYNC_SCOPE_APPROVAL_SUFFIX.format(task_id=task_id)
        else:
            reply = fallback_reply
        return (
            _decision(
                "async_draft_created",
                task_id=task_id,
                queued=do_queue,
                approval_required=want_gateway_queue and not do_queue,
            ),
            reply,
        )

    if mode_l == "auto" and channel_l == "async-task":
        return _decision("direct_reply"), fallback_reply

    # mode == auto, channels: telegram, n8n, other
    tag_kind = extract_tag_decision_kind(ai_output)
    if tag_kind == "async_draft_created":
        if not async_tasks_enabled():
            return (
                _decision("direct_reply"),
                fallback_reply
                + "\n\n[Async tasks disabled: enable async-tasks in SOLAR_SYSTEM_FEATURES.]",
            )
        if _n8n_long_disabled():
            return _decision("direct_reply"), N8N_AUTO_QUEUE_DISABLED_REPLY
        is_gateway = channel_l in GATEWAY_ASYNC_CHANNELS
        do_queue = is_gateway and scope_ok
        task_id, notify_warning = create_async_draft(
            user_text,
            ai_output,
            request_id,
            channel=channel_l,
            queue=do_queue,
            notify=do_queue,
            scope=scope,
            **origin_kwargs,
        )
        if not task_id:
            return (
                _decision("direct_reply"),
                fallback_reply + ASYNC_CREATE_FAILED_SUFFIX,
            )
        if do_queue:
            if not task_runtime_is_queued(task_id):
                return (
                    _decision(
                        "async_draft_created",
                        task_id=task_id,
                        queued=False,
                        approval_required=True,
                    ),
                    TASK_NOT_QUEUED_REPLY,
                )
            reply = gateway_async_reply(task_id, notify_warning=notify_warning)
        elif is_gateway:
            reply = fallback_reply + ASYNC_SCOPE_APPROVAL_SUFFIX.format(task_id=task_id)
        else:
            if "active" not in fallback_reply.lower():
                reply = (
                    f"{fallback_reply}\n\n"
                    f"I created draft `{task_id}`. Do you want me to activate it and queue it?"
                )
            else:
                reply = fallback_reply
        return (
            _decision(
                "async_draft_created",
                task_id=task_id,
                priority="normal",
                queued=do_queue,
                approval_required=(is_gateway and not do_queue) or (not is_gateway),
            ),
            reply,
        )
    if tag_kind == "direct_reply":
        return _decision("direct_reply"), fallback_reply

    return _decision("direct_reply"), fallback_reply



def decision_engine(
    mode: str,
    channel: str,
    ai_output: Optional[str],
    request_id: str,
    user_text: str,
) -> Dict[str, Any]:
    """Backward-compat helper for tests and tooling."""
    mode_l = mode.strip().lower()
    channel_l = channel.strip().lower()
    if mode_l not in VALID_MODES:
        raise ValueError(f"unsupported mode: {mode}")
    if mode_l == "auto" and channel_l not in ("async-task",) and ai_output is None:
        raise ValueError("auto mode requires ai_output for non-async-task channels")
    d, _ = resolve_decision(mode, channel, ai_output or "", user_text, request_id)
    return d


def parse_ai_decision_output(ai_output: str) -> Dict[str, Any]:
    """
    Normalize provider output to {decision, reply_text, _degraded?}.
    Uses <solar_decision> tags when present; otherwise plain text → direct_reply + _degraded.
    """
    if not ai_output or not str(ai_output).strip():
        raise ValueError("empty ai output")
    s = ai_output.strip()
    tag = extract_tag_decision_kind(s)
    stripped = strip_solar_metadata(s)
    if tag in ("direct_reply", "async_draft_created"):
        return {
            "decision": {"kind": tag, "task_id": None, "priority_suggested": None},
            "reply_text": stripped or s,
            "_degraded": False,
        }
    return {
        "decision": {"kind": "direct_reply", "task_id": None, "priority_suggested": None},
        "reply_text": s,
        "_degraded": True,
    }


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------

def build_prompt(
    system_prompt: str,
    user_text: str,
    conversation_id: str,
    mode: str,
    channel: str,
    jit_context: Optional[Dict[str, Any]] = None,
    recent: Optional[List[Dict[str, str]]] = None,
    summary: Optional[str] = None,
    continuity: Optional[Dict[str, Any]] = None,
) -> str:
    lines: List[str] = []
    lines.append(system_prompt)

    if jit_context:
        if jit_context.get("agent_content"):
            # JIT inline: agent file didn't exist, inject ephemeral role
            lines.append("")
            lines.append("## Agent Role (JIT)")
            lines.append(jit_context["agent_content"])
        elif jit_context.get("agent_path"):
            # Agent file exists: reference it — CLI reads from SOLAR_WORKSPACE
            lines.append("")
            lines.append("## Agent Role")
            lines.append(f"Read {jit_context['agent_path']} for your role definition before responding.")

    lines.append("")
    lines.append("Conversation context")
    lines.append(f"- conversation_id: {conversation_id}")
    lines.append(f"- channel: {channel}")
    lines.append(f"- mode: {mode}")
    if jit_context and jit_context.get("planet"):
        lines.append(f"- planet: {jit_context['planet']}")
    if jit_context and jit_context.get("jit_generated"):
        lines.append("- agent: jit (generated for this task)")
    lines.append("")
    if continuity:
        lines.append(format_continuity_block(continuity))
        lines.append("")
    if summary:
        lines.append("Conversation summary (previous turns):")
        lines.append(summary)
        lines.append("")
        if recent:
            lines.append("Most recent turns (supplement, newest last):")
            for item in recent:
                label = "USER" if item["role"] == "user" else "ASSISTANT"
                lines.append(f"{label}: {item['text']}")
            lines.append("")
    elif recent:
        lines.append("Recent turns (oldest -> newest):")
        for item in recent:
            label = "USER" if item["role"] == "user" else "ASSISTANT"
            lines.append(f"{label}: {item['text']}")
        lines.append("")
    lines.append("Current user message:")
    lines.append(user_text)
    lines.append("")
    mode_l = mode.strip().lower()
    channel_l = channel.strip().lower()
    if mode_l == "auto" and channel_l in ("telegram", "n8n", "app"):
        lines.append(
            f"[Solar routing] channel={channel_l}, mode=auto. "
            "If the request likely needs more than ~60 seconds (plans, audits, multi-file work, "
            "research, batch processing), do NOT execute it in this turn. Reply with a short ACK "
            "like 'On it. I will let you know when it is done.' and append "
            "<solar_decision>async_draft_created</solar_decision>. "
            "The router will queue the real work and notify on completion. "
            "Use <solar_decision>direct_reply</solar_decision> only for quick answers. "
            "Then append <solar_summary>...</solar_summary> as usual."
        )
    elif mode_l == "auto" and channel_l != "async-task":
        lines.append(
            "[Solar routing] mode=auto. Append <solar_decision>direct_reply</solar_decision> or "
            "<solar_decision>async_draft_created</solar_decision> before <solar_summary>."
        )
    elif mode_l == "direct_only":
        lines.append(
            "[Solar routing] mode=direct_only. Respond directly; include <solar_summary> but do not "
            "use <solar_decision> for async routing."
        )
        if channel_l == "async-task":
            lines.append(
                "[Solar async-task consent] This active task has already been approved to execute its "
                "task body and write declared artifacts/output paths. Ask for explicit approval only for "
                "external sends, deletions, credentials, irreversible actions, or changes outside the "
                "declared task scope. Prepare ≠ queue: do not expand into undeclared sends."
            )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Provider selection
# ---------------------------------------------------------------------------

DEFAULT_PROVIDER_PRIORITY = "codex,claude,agy,agent"


class UnsupportedProviderPriorityError(RuntimeError):
    """SOLAR_ROUTER_PROVIDER_PRIORITY is empty or contains unsupported tokens."""


_ENV_AGY_MIGRATION_ATTEMPTED = False


def _maybe_migrate_workspace_env_agy() -> None:
    """Run the one-time atomic .env bridge for a legacy updater transition.

    Old client updaters cannot execute migration code introduced by the target
    release. The first router selection in the new release therefore migrates
    an active legacy priority before provider selection. Failure is explicit and
    no provider is invoked.
    """
    global _ENV_AGY_MIGRATION_ATTEMPTED
    if _ENV_AGY_MIGRATION_ATTEMPTED:
        return

    env_path = SOLAR_WORKSPACE / ".env"
    if not env_path.is_file():
        _ENV_AGY_MIGRATION_ATTEMPTED = True
        return
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        return
    legacy_priority = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key in ("SOLAR_ROUTER_PROVIDER_PRIORITY", "SOLAR_AI_PROVIDER_PRIORITY"):
            tokens = {part.strip().casefold() for part in value.split(",")}
            if "gemini" in tokens:
                legacy_priority = True
                break
    if not legacy_priority:
        _ENV_AGY_MIGRATION_ATTEMPTED = True
        return
    migrator = (
        pathlib.Path(__file__).resolve().parent.parent.parent
        / "solar-client"
        / "scripts"
        / "migrate_workspace_env_agy.py"
    )
    if not migrator.is_file():
        raise UnsupportedProviderPriorityError(
            "legacy provider priority contains 'gemini', but the agy migration "
            "helper is missing; replace 'gemini' with 'agy' in workspace .env"
        )
    try:
        proc = subprocess.run(
            [sys.executable, str(migrator), str(env_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip()
            raise UnsupportedProviderPriorityError(
                "could not migrate legacy provider priority gemini→agy"
                + (f": {detail}" if detail else "")
            )
        text = env_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise UnsupportedProviderPriorityError(
            f"could not migrate legacy provider priority gemini→agy: {exc}"
        ) from exc
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        if key in ("SOLAR_ROUTER_PROVIDER_PRIORITY", "SOLAR_AI_PROVIDER_PRIORITY"):
            os.environ[key] = val
    _ENV_AGY_MIGRATION_ATTEMPTED = True


def _provider_priority(*, migrate_legacy: bool = True) -> List[str]:
    """Return configured provider order. Never silently expands to all providers.

    Unknown tokens (including retired ``gemini``) raise with a clear error so
    misconfiguration cannot fall through to a different primary provider.
    """
    if migrate_legacy:
        _maybe_migrate_workspace_env_agy()
    raw = (
        os.getenv("SOLAR_ROUTER_PROVIDER_PRIORITY")
        or os.getenv("SOLAR_AI_PROVIDER_PRIORITY")
        or DEFAULT_PROVIDER_PRIORITY
    )
    seen: set = set()
    result: List[str] = []
    unknown: List[str] = []
    for p in raw.split(","):
        p = p.strip().lower()
        if not p:
            continue
        if p in PROVIDERS:
            if p not in seen:
                seen.add(p)
                result.append(p)
        else:
            unknown.append(p)
    if unknown:
        hint = ""
        if "gemini" in unknown:
            hint = " Gemini CLI was retired; replace 'gemini' with 'agy' (Antigravity)."
        raise UnsupportedProviderPriorityError(
            "unsupported provider(s) in SOLAR_ROUTER_PROVIDER_PRIORITY: "
            f"{', '.join(unknown)}. "
            f"supported: {', '.join(sorted(PROVIDERS))}.{hint}"
        )
    if not result:
        raise UnsupportedProviderPriorityError(
            "SOLAR_ROUTER_PROVIDER_PRIORITY has no supported providers "
            f"(raw={raw!r}). supported: {', '.join(sorted(PROVIDERS))}."
        )
    return result


def _grant(state_home: Optional[str]) -> tuple:
    """Extra positional argument for the provider helpers: none unless a state home was declared."""
    return (state_home,) if state_home else ()


def _task_input_provider(identity, provider=None):
    """Check execution authority even when telemetry cannot write an attempt."""
    try:
        with solar_state.read_session() as store:
            pinned = store.task_input_measurement_provider(identity["task_id"], identity["token"])
    except (OSError, sqlite3.Error, solar_state.StateBusy, solar_state.StateUnavailable) as exc:
        raise solar_state.ReviewInputsInvalid("task input reservation could not be verified") from exc
    if provider and pinned and provider != pinned:
        raise solar_state.ReviewInputsInvalid("task input provider mismatch")
    return pinned


def _run_task_input_provider(provider, prompt, state_home, identity):
    from ask_metering import StateObserver, output_flags

    adapter = PROVIDERS[provider]
    # Custom commands keep their output contract unless they explicitly opt into structured events.
    override = os.getenv(f"SOLAR_ROUTER_{provider.upper()}_CMD") or os.getenv(f"SOLAR_AI_{provider.upper()}_CMD")
    structured = provider in solar_state.VERIFIED_PROFILES["ask_readonly_v1"] and (
        not override or all(flag in shlex.split(override) for flag in output_flags(provider)))
    observer = StateObserver(solar_state, identity["task_id"], identity["token"],
                             identity["router_id"], provider, task_input=True,
                             record=not identity.get("attempt_close_failed"))
    if identity.get("unrecorded_attempt"):
        observer.capture_problem("prior_attempt_unrecorded")
    if observer.id is None:
        identity["unrecorded_attempt"] = True
    outcome = "failed"
    def validate_provider():
        _task_input_provider(identity, provider)

    try:
        if structured:
            answer = adapter.run(prompt, state_home=state_home, observer=observer, before_launch=validate_provider)
        else:
            validate_provider()
            observer.capture_problem("unstructured_output")
            answer = run_strict_provider(provider, prompt, state_home)[0]
        validate_provider()
        outcome = "success"
    except (TimeoutError, subprocess.TimeoutExpired):
        outcome = "timeout"
        raise
    finally:
        if not observer.finish(outcome, launch_unconfirmed=not structured):
            # Leave this evidence unfinished and carry on without recording more
            # attempts rather than competing for the outstanding ledger entry.
            identity["attempt_close_failed"] = True
    validate_provider()
    return answer


def run_with_fallback(prompt: str, state_home: Optional[str] = None, *, task_input_run=None) -> tuple:
    from ask_metering import CaptureError

    providers = _provider_priority()
    last_error: Optional[Exception] = None
    for name in providers:
        try:
            if task_input_run is not None:
                return _run_task_input_provider(name, prompt, state_home, task_input_run), name
            output = PROVIDERS[name].run(prompt, state_home=state_home) if state_home else PROVIDERS[name].run(prompt)
            return output, name
        except (CaptureError, solar_state.StaleToken, solar_state.ReviewInputsInvalid,
                solar_state.ContinuationInvariantBroken):
            raise
        except StateHomeError as exc:
            if exc.code != "state_home_unsupported_provider":
                raise  # the home itself is unusable: another client would not fix it
            last_error = exc
            print(f"[solar-router] provider {name} cannot grant the state home: {exc}", file=sys.stderr)
        except Exception as exc:
            last_error = exc
            print(f"[solar-router] provider {name} failed: {exc}", file=sys.stderr)
    if isinstance(last_error, StateHomeError):
        raise last_error
    raise RuntimeError(f"all providers failed. last error: {last_error}")


def run_strict_provider(provider: str, prompt: str, state_home: Optional[str] = None,
                        *, literal_prompt: bool = False) -> tuple:
    if literal_prompt:
        output = PROVIDERS[provider].run(prompt, literal_prompt=True)
    else:
        output = PROVIDERS[provider].run(prompt, state_home=state_home) if state_home else PROVIDERS[provider].run(prompt)
    return output, provider


def stream_provider(prompt: str, provider_override: Optional[str] = None, state_home: Optional[str] = None):
    if provider_override and provider_override in PROVIDERS:
        name = provider_override
    else:
        providers = _provider_priority()
        name = providers[0] if providers else next(iter(PROVIDERS))
    kwargs = {"state_home": state_home} if state_home else {}
    for chunk in PROVIDERS[name].stream(prompt, **kwargs):
        yield chunk, name


# ---------------------------------------------------------------------------
# Request parsing
# ---------------------------------------------------------------------------

def parse_request_payload(raw: str) -> Dict[str, Any]:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as strict_exc:
        payload = json.loads(raw, strict=False)
        print(f"[solar-router] non-strict JSON parse: {strict_exc}", file=sys.stderr)
        return payload


def _failed(request_id: str, error_code: str, error: str, provider_used: Any = None) -> Dict[str, Any]:
    return {
        "status": "failed",
        "request_id": request_id,
        "provider_used": provider_used,
        "reply_text": "",
        "decision": {"kind": "direct_reply", "task_id": None, "priority_suggested": None},
        "error_code": error_code,
        "error": error,
    }


def _failed_after_audit(
    router_id: str,
    t_start: float,
    request_id: str,
    error_code: str,
    error: str,
    provider_used: Any = None,
    prompt_chars: int = 0,
    task_id: Optional[str] = None,
) -> Dict[str, Any]:
    audit_log(
        router_id,
        "end",
        status="failed",
        error_code=error_code,
        error=error,
        provider=provider_used,
        duration_ms=int((time.monotonic() - t_start) * 1000),
        prompt_chars=prompt_chars,
        **({"task_id": task_id} if task_id is not None else UNMETERED_INTERACTIVE),
    )
    return _failed(request_id, error_code, error, provider_used)


def _writing_route(payload):
    """Run only the approved definition, without conversational inputs or side effects."""
    identity = payload.get("execution")
    request_id = str(payload.get("request_id") or "unknown")
    router_id = str(uuid.uuid4())
    t_start = time.monotonic()
    provider = None
    audit_log(router_id, "start", request_id=request_id, channel="async-task",
              execution_profile="native_write_v1")

    def fail(code, message):
        audit_log(router_id, "end", status="failed", provider=provider, error_code=code,
                  execution_profile="native_write_v1",
                  duration_ms=int((time.monotonic() - t_start) * 1000))
        return _failed(request_id, code, message, provider)

    try:
        if (not isinstance(identity, dict) or set(identity) != {"task_id", "token", "profile"}
                or identity["profile"] != "native_write_v1"
                or payload.get("channel") != "async-task" or payload.get("state_home")):
            raise solar_state.StateError("subtask_authorization_required")
        with solar_state.session() as store:
            snapshot = store.writing_child_snapshot(identity["task_id"], identity["token"])
        fields = snapshot["fields"]
        provider = solar_state._writing_provider(fields["provider"])
        requested = solar_state._writing_provider(payload.get("provider"))
        if requested and requested != provider:
            raise solar_state.StateError("subtask_authorization_required")
        # No global prompt, JIT, caller text, history, continuity, decision parsing
        # or conversation/summary writes. The approved definition is the prompt.
        prompt = snapshot["definition"]
        allowed = snapshot["writing_providers"]
        candidates = [provider] if provider else [p for p in _provider_priority(migrate_legacy=False) if p in allowed]
        if not candidates:
            raise solar_state.StateError("subtask_authorization_required")
        last_error = None
        for candidate in candidates:
            # Never grant a custom command the parent's derived authorization.
            if any(os.getenv(key) for key in (f"SOLAR_ROUTER_{candidate.upper()}_CMD",
                                              f"SOLAR_AI_{candidate.upper()}_CMD")):
                if provider:
                    raise solar_state.StateError("subtask_authorization_required")
                last_error = RuntimeError(f"provider {candidate} has a command override")
                continue
            with solar_state.session() as store:
                current = store.writing_child_snapshot(identity["task_id"], identity["token"])
            if current != snapshot:
                raise solar_state.StateError("subtask_authorization_required")
            access = solar_state.parse_access_policy(fields["access_policy"])
            if str(pathlib.Path(PROVIDERS[candidate].get_cwd()).resolve()) != access["scopes"][0]:
                raise solar_state.StateError("subtask_authorization_required")
            try:
                output, used = run_strict_provider(candidate, prompt, literal_prompt=True)
            except Exception as exc:
                if provider:
                    raise
                last_error = exc
                audit_log(router_id, "provider_attempt_failed", task_id=identity["task_id"],
                          provider=candidate, execution_profile="native_write_v1")
                continue
            audit_log(router_id, "end", status="success", task_id=identity["task_id"],
                      provider=used, execution_profile="native_write_v1", prompt_chars=len(prompt),
                      duration_ms=int((time.monotonic() - t_start) * 1000))
            return dict(status="success", request_id=request_id, provider_used=used,
                        provider=used, reply_text=output, error=None, error_code=None)
        raise RuntimeError(f"all approved providers failed. last error: {last_error}")
    except solar_state.StateError as exc:
        return fail("subtask_authorization_required", str(exc))
    except UnsupportedProviderPriorityError as exc:
        return fail("invalid_provider_priority", str(exc))
    except Exception as exc:
        return fail("provider_locked_failed" if provider else "provider_execution_failed", str(exc))


def _restricted_route(payload, *, stream=False):
    """An internal ID/token-bound execution; no interactive context or decisions."""
    if isinstance(payload.get("execution"), dict) and payload["execution"].get("profile") == "native_write_v1":
        return _writing_route(payload)
    from execution_profiles import ProfileError, verify_envelope, verify_sources
    request_id = str(payload.get("request_id") or "unknown")
    identity = payload.get("execution")
    channel = str(payload.get("channel") or "other").strip().lower()
    if channel not in VALID_CHANNELS:
        channel = "other"
    router_id = str(uuid.uuid4())
    t_start = time.monotonic()

    def end_audit(**fields):
        audit_log(router_id, "end", duration_ms=int((time.monotonic() - t_start) * 1000), **fields)

    task_id = token = None
    provider = None
    adapter = None
    observation_sink = None
    metering_timed_out = False
    try:
        if not isinstance(identity, dict) or set(identity) != {"task_id", "token", "profile"}:
            raise ProfileError("review_input_mismatch")
        task_id, token, profile = (identity[key] for key in ("task_id", "token", "profile"))
        with solar_state.session() as store:
            snapshot = store.execution_snapshot(task_id, token, profile)
        fields = snapshot["fields"]
        provider = fields["provider"]
        if provider not in solar_state.VERIFIED_PROFILES.get(profile, frozenset()):
            raise ProfileError("execution_profile_unsupported")
        if payload.get("provider") and payload["provider"] != provider:
            raise ProfileError("review_input_mismatch")
        manifest = verify_envelope(fields["review_input_manifest"], fields["review_input_digest"],
                                   provider=provider, profile=profile)
        access = solar_state.parse_access_policy(fields["access_policy"])
        if not access or access["mode"] != "read":
            raise ProfileError("review_input_mismatch")
        verify_sources(manifest, access["scopes"])

        def before_launch():
            with solar_state.session() as store:
                current = store.execution_snapshot(task_id, token, profile)
            if current != snapshot:
                raise ProfileError("review_input_mismatch")
            verify_sources(manifest, access["scopes"])

        audit_log(router_id, "start", request_id=request_id, task_id=task_id, channel=channel,
                  execution_profile=profile, review_input_digest=fields["review_input_digest"], stream=stream)
        review = dict(manifest=manifest, expected=fields["review_input_digest"],
                      profile=profile, before_launch=before_launch)
        # Every restricted execution is metered, whatever its profile.
        from ask_metering import StateObserver
        observation_sink = StateObserver(solar_state, task_id, token, router_id, provider, manifest.get("model"))
        review["observation_sink"] = observation_sink
        adapter = PROVIDERS[provider]
        adapter.last_review_preflight = {}
        if stream:
            output = "".join(adapter.stream("", review=review))
        else:
            output = adapter.run("", review=review)
        if observation_sink is not None:
            try:
                observation_sink.finish("success")
            except Exception:
                # The final answer is already complete. Keep it; the unclosed meter
                # remains visibly incomplete rather than forcing paid work to repeat.
                try:
                    audit_log(router_id, "token_capture_incomplete", task_id=task_id)
                except Exception:
                    pass
            observation_sink = None
        end_audit(status="success", task_id=task_id,
                  provider=provider, execution_profile=profile, stream=stream,
                  usage=getattr(adapter, "last_usage", None),
                  review_preflight=getattr(adapter, "last_review_preflight", {}))
        return dict(status="success", request_id=request_id, provider_used=provider,
                    provider=provider, reply_text=output, usage=getattr(adapter, "last_usage", None),
                    error=None, error_code=None,
                    review_preflight=getattr(adapter, "last_review_preflight", {}))
    except solar_state.StaleToken:
        # The identity is not the current one: nothing to release, and nothing of this caller's to withdraw.
        end_audit(status="failed", task_id=task_id, error_code="review_input_mismatch", stream=stream)
        return _failed(request_id, "review_input_mismatch", "review_input_mismatch", provider)
    except (ProfileError, solar_state.ReviewInputsInvalid, solar_state.FormatError, ValueError, TypeError, KeyError) as exc:
        code = getattr(exc, "code", "review_input_mismatch")
        released = False
        if code in ("review_input_mismatch", "review_input_too_large") and task_id and token:
            try:
                with solar_state.session() as store:
                    store.task_reprepare(task_id, token, code)
                released = True
            except solar_state.StateError:
                pass  # a stale caller cannot release another execution's reservation
        detail = getattr(exc, "detail", None)
        metadata = getattr(adapter, "last_review_preflight", {})
        end_audit(status="failed", task_id=task_id, error_code=code, stream=stream,
                  error_detail=detail, review_preflight=metadata)
        message = code
        if isinstance(detail, dict) and detail.get("reason"):
            # Operators read this in the task log; the detail holds no free-form CLI text.
            message = " ".join(str(detail[k]) for k in ("stage", "reason", "option") if detail.get(k))
            message = f"{code}: {message}"
        return dict(_failed(request_id, code, message, provider), claim_released=released,
                    error_detail=detail, review_preflight=metadata)
    except solar_state.StateError as exc:
        # A busy or unavailable base (a cutover is running) says nothing about the review inputs:
        # the approval and the claim stay as they are and the caller sees a transient failure.
        metadata = getattr(adapter, "last_review_preflight", {})
        end_audit(status="failed", task_id=task_id, error_code="state_unavailable",
                  stream=stream, review_preflight=metadata)
        return dict(_failed(request_id, "state_unavailable", str(exc), provider), review_preflight=metadata)
    except Exception as exc:
        if observation_sink is not None and isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
            metering_timed_out = True
            observation_sink.capture_problem("cli_timeout")
        metadata = getattr(adapter, "last_review_preflight", {})
        end_audit(status="failed", task_id=task_id,
                  error_code="provider_locked_failed", stream=stream, review_preflight=metadata)
        return dict(_failed(request_id, "provider_locked_failed", str(exc), provider), review_preflight=metadata)

    finally:
        if observation_sink is not None:
            try:
                observation_sink.finish("timeout" if metering_timed_out else "failed")
            except Exception:
                # Never mask the route outcome if final measurement persistence also fails.
                # Already committed observations remain and project as incomplete.
                try:
                    audit_log(router_id, "token_capture_incomplete", task_id=task_id)
                except Exception:
                    pass


# ---------------------------------------------------------------------------
# Core routing — streaming
# ---------------------------------------------------------------------------

def _route_stream(raw: str, state_home: Optional[str] = None):
    """Streaming variant. Yields JSONL lines; final done includes decision + reply_text."""
    if not raw:
        yield json.dumps({"type": "done", "status": "failed", "error": "missing input", "provider": None, "request_id": "unknown"})
        return

    try:
        payload = parse_request_payload(raw)
    except json.JSONDecodeError as exc:
        yield json.dumps({"type": "done", "status": "failed", "error": str(exc), "provider": None, "request_id": "unknown"})
        return

    if "execution" in payload:
        result = _restricted_route(payload, stream=True)
        if result["status"] == "success":
            yield json.dumps({"type": "chunk", "text": result["reply_text"]}, ensure_ascii=False)
        yield json.dumps(dict(result, type="done"), ensure_ascii=False)
        return

    request_id = str(payload.get("request_id", "")).strip() or "unknown"
    router_id = str(uuid.uuid4())
    t_start = time.monotonic()
    user_id = str(payload.get("user_id", "")).strip()
    session_id = str(payload.get("session_id", "")).strip()
    text = str(payload.get("text", "")).strip()
    channel = str(payload.get("channel", "other")).strip().lower()
    mode = str(payload.get("mode", "auto")).strip().lower()
    provider_override = str(payload.get("provider") or "").strip().lower() or None

    if channel not in VALID_CHANNELS:
        channel = "other"
    if mode not in VALID_MODES:
        yield json.dumps({"type": "done", "status": "failed", "error": f"invalid mode: {mode}", "provider": None, "request_id": request_id})
        return

    if not text:
        yield json.dumps({"type": "done", "status": "failed", "error": "missing text", "provider": None, "request_id": request_id})
        return

    if mode == "async_only" and not async_tasks_enabled():
        yield json.dumps({"type": "done", "status": "failed", "error": "async_tasks_disabled", "provider": None, "request_id": request_id, "error_code": "async_tasks_disabled"})
        return

    conversation_id = conversation_key(session_id, user_id)
    conv_path = conversation_file(conversation_id)
    metadata = payload.get("metadata") or {}
    jit_context = resolve_jit_context(metadata) if metadata else None
    audit_log(router_id, "start", request_id=request_id, user_id=user_id, channel=channel, mode=mode, metadata=metadata, stream=True)
    system_prompt = read_system_prompt()
    summary, recent = conversation_context(conversation_id, conv_path)
    continuity = load_continuity()
    touch_continuity_channel(channel)
    continuity = load_continuity() or continuity
    prompt = build_prompt(
        system_prompt,
        text,
        conversation_id,
        mode,
        channel,
        jit_context,
        recent=recent,
        summary=summary,
        continuity=continuity,
    )

    provider_used: Optional[str] = None
    usage: Optional[Dict[str, Any]] = None
    full_text_parts: list[str] = []

    try:
        if provider_override:
            for chunk, provider_used in stream_provider(prompt, provider_override, *_grant(state_home)):
                full_text_parts.append(chunk)
                yield json.dumps({"type": "chunk", "text": chunk}, ensure_ascii=False)
        else:
            for chunk, provider_used in stream_provider(prompt, None, *_grant(state_home)):
                full_text_parts.append(chunk)
                yield json.dumps({"type": "chunk", "text": chunk}, ensure_ascii=False)
    except UnsupportedProviderPriorityError as exc:
        audit_log(router_id, "end", status="failed", error_code="invalid_provider_priority", error=str(exc),
                  provider=provider_used, stream=True,
                  duration_ms=int((time.monotonic() - t_start) * 1000), **UNMETERED_INTERACTIVE)
        yield json.dumps(
            {
                "type": "done",
                "status": "failed",
                "error": str(exc),
                "provider": provider_used,
                "request_id": request_id,
                "error_code": "invalid_provider_priority",
            }
        )
        return
    except StateHomeError as exc:
        audit_log(router_id, "end", status="failed", error_code=exc.code, error=str(exc), provider=provider_used,
                  stream=True, duration_ms=int((time.monotonic() - t_start) * 1000), **UNMETERED_INTERACTIVE)
        yield json.dumps({"type": "done", "status": "failed", "error": str(exc), "provider": provider_used,
                          "request_id": request_id, "error_code": exc.code})
        return
    except Exception as exc:
        audit_log(router_id, "end", status="failed", error=str(exc), provider=provider_used, stream=True,
                  duration_ms=int((time.monotonic() - t_start) * 1000), **UNMETERED_INTERACTIVE)
        yield json.dumps({"type": "done", "status": "failed", "error": str(exc), "provider": provider_used, "request_id": request_id})
        return

    ai_output = "".join(full_text_parts)

    if provider_used:
        provider_obj = PROVIDERS.get(provider_used)
        provider_usage = getattr(provider_obj, "last_usage", None)
        if isinstance(provider_usage, dict):
            usage = provider_usage

    decision, reply_text = resolve_decision(
        mode,
        channel,
        ai_output,
        text,
        request_id,
        origin=origin_from_metadata(metadata, request_id),
    )

    append_message(conv_path, "user", text)
    append_message(conv_path, "assistant", reply_text)
    new_summary = extract_summary_from_output(ai_output)
    if new_summary:
        save_summary(conversation_id, new_summary)
        maybe_update_continuity_from_summary(new_summary, channel)

    audit_log(
        router_id,
        "end",
        status="success",
        provider=provider_used,
        duration_ms=int((time.monotonic() - t_start) * 1000),
        prompt_chars=len(prompt),
        decision_kind=decision.get("kind"),
        stream=True,
        jit_generated=bool(jit_context and jit_context.get("jit_generated")),
        history_turns=len(recent) // 2,
        summary_used=summary is not None,
        **UNMETERED_INTERACTIVE,
        summary_updated=new_summary is not None,
        **material_audit_fields(
            text=text,
            channel=channel,
            mode=mode,
            decision=decision,
            jit_context=jit_context,
            scope=decision.get("async_scope") if isinstance(decision.get("async_scope"), dict) else None,
        ),
    )

    yield json.dumps(
        {
            "type": "done",
            "status": "success",
            "provider": provider_used,
            "request_id": request_id,
            "usage": usage,
            "error": None,
            "prompt_chars": len(prompt),
            "reply_text": reply_text,
            "decision": decision,
            "history_turns": len(recent) // 2,
            "summary_used": summary is not None,
            "summary_updated": new_summary is not None,
        },
        ensure_ascii=False,
    )


# ---------------------------------------------------------------------------
# Core routing — non-streaming
# ---------------------------------------------------------------------------

def _route(raw: str, state_home: Optional[str] = None) -> Dict[str, Any]:
    if not raw:
        return _failed("unknown", "missing_input", "missing stdin payload")

    try:
        payload = parse_request_payload(raw)
    except json.JSONDecodeError as exc:
        return _failed("unknown", "invalid_json", f"invalid JSON input: {exc}")

    if "execution" in payload:
        return _restricted_route(payload)

    request_id = str(payload.get("request_id", "")).strip() or "unknown"
    router_id = str(uuid.uuid4())
    session_id = str(payload.get("session_id", "")).strip()
    user_id = str(payload.get("user_id", "")).strip()
    text = str(payload.get("text", "")).strip()
    channel = str(payload.get("channel", "other")).strip().lower()
    mode = str(payload.get("mode", "auto")).strip().lower()
    provider_override = str(payload.get("provider") or "").strip().lower()

    if not text:
        return _failed(request_id, "missing_text", "missing text field")

    if mode not in VALID_MODES:
        return _failed(request_id, "invalid_mode", f"unsupported mode: {mode}. valid: {sorted(VALID_MODES)}")

    if provider_override and provider_override not in SUPPORTED_PROVIDERS:
        return _failed(request_id, "unsupported_provider", f"unsupported provider: {provider_override}")

    if channel not in VALID_CHANNELS:
        channel = "other"

    task_input_run = payload.get("task_input_run")
    if "task_input_run" in payload:
        try:
            if (not isinstance(task_input_run, dict) or set(task_input_run) != {"task_id", "token"}
                    or channel != "async-task" or mode != "direct_only"):
                raise ValueError("invalid task input execution")
            pinned = _task_input_provider(task_input_run, provider_override)
            provider_override = pinned or provider_override
            task_input_run["router_id"] = router_id
        except (ValueError, solar_state.StateError):
            return _failed(request_id, "task_input_measurement_invalid", "Invalid task input execution")

    conversation_id = conversation_key(session_id, user_id)
    conv_path = conversation_file(conversation_id)

    t_start = time.monotonic()
    metadata = payload.get("metadata") or {}
    audit_task = {"task_id": task_input_run["task_id"]} if task_input_run else {}
    audit_log(router_id, "start", request_id=request_id, user_id=user_id, channel=channel, mode=mode,
              metadata=metadata, **audit_task)

    if mode == "async_only" and not async_tasks_enabled():
        return _failed_after_audit(
            router_id,
            t_start,
            request_id,
            "async_tasks_disabled",
            "async-tasks feature not enabled in SOLAR_SYSTEM_FEATURES",
            **audit_task,
        )

    jit_context = resolve_jit_context(metadata) if metadata else None
    system_prompt = read_system_prompt()
    summary, recent = conversation_context(conversation_id, conv_path)
    continuity = load_continuity()
    touch_continuity_channel(channel)
    continuity = load_continuity() or continuity
    prompt = build_prompt(
        system_prompt,
        text,
        conversation_id,
        mode,
        channel,
        jit_context,
        recent=recent,
        summary=summary,
        continuity=continuity,
    )

    provider_used: Optional[str] = None
    try:
        if task_input_run is not None and provider_override:
            ai_output = _run_task_input_provider(provider_override, prompt, state_home, task_input_run)
            provider_used = provider_override
        elif provider_override:
            ai_output, provider_used = run_strict_provider(provider_override, prompt, *_grant(state_home))
        elif task_input_run is not None:
            ai_output, provider_used = run_with_fallback(prompt, state_home, task_input_run=task_input_run)
        else:
            ai_output, provider_used = run_with_fallback(prompt, *_grant(state_home))
    except UnsupportedProviderPriorityError as exc:
        return _failed_after_audit(
            router_id,
            t_start,
            request_id,
            "invalid_provider_priority",
            str(exc),
            provider_used,
            prompt_chars=len(prompt), **audit_task,
        )
    except StateHomeError as exc:
        return _failed_after_audit(
            router_id, t_start, request_id, exc.code, str(exc), provider_used, prompt_chars=len(prompt), **audit_task,
        )
    except Exception as exc:
        if provider_override:
            return _failed_after_audit(
                router_id,
                t_start,
                request_id,
                "provider_locked_failed",
                str(exc),
                provider_used,
                prompt_chars=len(prompt), **audit_task,
            )
        return _failed_after_audit(
            router_id,
            t_start,
            request_id,
            "all_providers_failed",
            str(exc),
            provider_used,
            prompt_chars=len(prompt), **audit_task,
        )

    decision, reply_text = resolve_decision(
        mode,
        channel,
        ai_output,
        text,
        request_id,
        origin=origin_from_metadata(metadata, request_id),
    )

    append_message(conv_path, "user", text)
    append_message(conv_path, "assistant", reply_text)
    new_summary = extract_summary_from_output(ai_output)
    if new_summary:
        save_summary(conversation_id, new_summary)
        maybe_update_continuity_from_summary(new_summary, channel)

    audit_log(
        router_id,
        "end",
        status="success",
        provider=provider_used,
        duration_ms=int((time.monotonic() - t_start) * 1000),
        prompt_chars=len(prompt),
        decision_kind=decision.get("kind"),
        jit_generated=bool(jit_context and jit_context.get("jit_generated")),
        history_turns=len(recent) // 2,
        summary_used=summary is not None,
        **(audit_task or UNMETERED_INTERACTIVE),
        summary_updated=new_summary is not None,
        **material_audit_fields(
            text=text,
            channel=channel,
            mode=mode,
            decision=decision,
            jit_context=jit_context,
            scope=decision.get("async_scope") if isinstance(decision.get("async_scope"), dict) else None,
        ),
    )

    return {
        "status": "success",
        "request_id": request_id,
        "provider_used": provider_used,
        "reply_text": reply_text,
        "decision": decision,
        "error_code": None,
        "error": None,
    }


# ---------------------------------------------------------------------------
# State home: the one folder a task may write to besides the workspace (issue #175)
# ---------------------------------------------------------------------------

def _state_home_request(raw: str) -> Tuple[Optional[str], Optional[Tuple[str, str, str]]]:
    """Resolve the state home a request names, from names only: `{"planet", "skill", "workspace"}`.

    Returns `(path, None)`, `(None, None)` when none is declared, or `(None, (request_id, code, message))`.
    The request never carries a path to open: the router derives the official folder itself, with the
    same function the worker uses, so no payload can open another folder. Only an `async-task` request
    may declare one, never a restricted one (`execution`), and the workspace the worker validated must
    be this router's own. The request is parsed exactly as `_route` parses it.
    """
    try:
        payload = parse_request_payload(raw)
        value = payload.get("state_home")
    except (ValueError, AttributeError):
        return None, None
    if value is None:
        return None, None
    request_id = str(payload.get("request_id") or "")
    if payload.get("channel") != "async-task":
        return None, (request_id, "state_home_invalid", "only an async-task request may declare a state home")
    if "execution" in payload:
        return None, (request_id, "state_home_invalid", "a restricted request cannot declare a state home")
    if not (isinstance(value, dict) and all(isinstance(value.get(k), str) for k in ("planet", "skill", "workspace"))):
        return None, (request_id, "state_home_invalid",
                      "state_home must be {\"planet\": ..., \"skill\": ..., \"workspace\": ...}")
    workspace = pathlib.Path(SOLAR_WORKSPACE).resolve()
    if pathlib.Path(value["workspace"]).resolve() != workspace:
        return None, (request_id, "state_home_invalid", "the task's workspace is not this router's workspace")
    try:
        return str(resolve_state_home(workspace, value["planet"], value["skill"])), None
    except StateHomeError as exc:
        return None, (request_id, exc.code, str(exc))


def route(raw: str) -> Dict[str, Any]:
    path, refused = _state_home_request(raw)
    if refused:
        return _failed(*refused)
    return _route(raw, state_home=path)


def route_stream(raw: str):
    path, refused = _state_home_request(raw)
    if refused:
        request_id, code, message = refused
        yield json.dumps({"type": "done", "status": "failed", "error": message, "provider": None,
                          "request_id": request_id, "error_code": code})
        return
    yield from _route_stream(raw, state_home=path)
