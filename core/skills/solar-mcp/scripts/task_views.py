"""Read side of tasks, and schedule planning.

Everything here is read-only: it opens `state.sqlite` through a read session and
never writes. Writes live in `operations.py`.
"""
from __future__ import annotations

import datetime
import re
import sys
from typing import Optional
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))

import capability_registry  # noqa: E402
from mcp_context import OperationError  # noqa: E402
import runtime_views  # noqa: E402  (solar-state/scripts is on sys.path via mcp_context)

_UTC = datetime.timezone.utc
_VIEWS = ("detail", "instructions", "config", "status", "result", "error", "history", "usage",
          "continuation")
_LEGACY_STATE = {"drafts": "draft"}
_RUNTIME_SECTIONS = ("Execution Error", "Subtask results", "Delivery")
_RESULT_SECTIONS = ("Result", "Resultado", "Delivery", "Subtask results")
_ERROR_SECTIONS = ("Execution Error", "Error")
_IDENTITY = ("workspace_id", "agent", "planet", "responsibility", "agent_contract")
_LIMIT_BYTES = 60000


ViewError = OperationError


# ---------------------------------------------------------------------------
# schedule planning
# ---------------------------------------------------------------------------

def _now_utc() -> datetime.datetime:
    return datetime.datetime.now(_UTC)


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ViewError("schedule_invalid", f"unknown time zone {name!r}") from None


def _recurring_windows(local, zone, allowed):
    """Project the legacy recurring rule onto consecutive UTC minutes."""
    from solar_state import recurring_windows

    return recurring_windows(local, zone, allowed)


def next_occurrences(time: str, weekdays, zone: str, after=None, count: int = 4) -> list[dict]:
    """The next local wall-clock occurrences, with their offsets.

    Local times that do not exist (the skipped hour of a spring-forward day) are
    left out. Use start_windows for the worker's eligibility.
    """
    info = _zone(zone)
    hour, minute = (int(part) for part in time.split(":"))
    after = (after or _now_utc()).astimezone(_UTC)
    allowed = set(weekdays or range(1, 8))
    day = after.astimezone(info).date()
    found = []
    for _ in range(800):
        if day.isoweekday() in allowed:
            local = datetime.datetime(day.year, day.month, day.day, hour, minute, tzinfo=info)
            instant = local.astimezone(_UTC)
            exists = instant.astimezone(info).replace(tzinfo=None) == local.replace(tzinfo=None)
            if exists and instant > after:
                found.append(dict(local=local.isoformat(), utc=instant.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                  weekday=day.isoweekday(), utc_offset=local.strftime("%z")))
                if len(found) == count:
                    break
        day += datetime.timedelta(days=1)
    return found


def start_windows(time: str, weekdays, zone: str, after=None, count: int = 4, *,
                  recurring: bool = False) -> list[dict]:
    """Upcoming eligibility windows, including one already open at `after`.

    Bounds are inclusive local clock minutes with UTC offsets. A repeated hour
    can split a recurring occurrence into two distinct windows.
    """
    from solar_state import one_off_schedule_window

    info = _zone(zone)
    hour, minute = (int(part) for part in time.split(":"))
    after = (after or _now_utc()).astimezone(_UTC).replace(second=0, microsecond=0)
    allowed = set(weekdays or range(1, 8))
    day = after.astimezone(info).date() - datetime.timedelta(days=1)
    found = []
    for _ in range(800):
        local = datetime.datetime(day.year, day.month, day.day, hour, minute)
        if recurring:
            windows = _recurring_windows(local, info, allowed)
        else:
            window = one_off_schedule_window(local, info) if day.isoweekday() in allowed else None
            windows = [window] if window else []
        for start, end in windows:
            if end >= after:
                found.append(dict(not_before=start.astimezone(info).isoformat(),
                                  not_after=end.astimezone(info).isoformat()))
                if len(found) == count:
                    return found
        day += datetime.timedelta(days=1)
    return found


def plan_schedule(*, time, weekdays, zone, recurring, after=None) -> dict:
    """Validate a schedule and derive what depends on it.

    A wall-clock schedule needs an explicit IANA zone: without one the hour
    would follow whichever host runs the queue. A recurring task needs a clock
    time: the worker tells one occurrence from the next by it.
    """
    # `scheduled_time: now` (create.sh --queued) means "no clock restriction".
    # Weekdays are kept: without a real HH:MM they are refused below, so a task that
    # inherited "now" cannot be stored as "Fridays" while still running on any day.
    if time == "now":
        time = None
    scheduled = bool(time or weekdays)
    notes = []
    plan = dict(scheduled_time=time, scheduled_weekdays=list(weekdays or []),
                scheduled_timezone=zone, recurring=bool(recurring),
                next_occurrences=[], start_windows=[], notes=notes)
    if scheduled:
        if not zone:
            raise ViewError("schedule_invalid",
                            "scheduled_timezone is required with a schedule (e.g. Europe/Madrid)")
        _zone(zone)
        if weekdays and not time:
            raise ViewError("schedule_invalid", "scheduled_weekdays needs scheduled_time")
        if time.split(":")[0] == "02":
            notes.append("02:00-02:59 may be skipped by a clock change; only valid start minutes are shown.")
        after = after or _now_utc()
        plan["next_occurrences"] = next_occurrences(time, weekdays, zone, after)
        plan["start_windows"] = start_windows(time, weekdays, zone, after, recurring=recurring)
    if recurring and not time:
        raise ViewError("schedule_invalid",
                        "a recurring task needs scheduled_time (and scheduled_timezone): "
                        "its schedule is what keeps one occurrence from running twice")
    return plan


# ---------------------------------------------------------------------------
# task reading
# ---------------------------------------------------------------------------

def _values(task: dict) -> dict:
    import solar_state

    return {key: solar_state.value_of(rest) for key, rest in task["frontmatter"]}


def _weekdays(text) -> list[int]:
    return [int(part) for part in str(text or "").split(",") if part.strip().isdigit()]


def _schedule(values: dict) -> dict:
    block = dict(time=values.get("scheduled_time"), weekdays=_weekdays(values.get("scheduled_weekdays")),
                 timezone=values.get("scheduled_timezone"),
                 recurring=str(values.get("recurring") or "").lower() == "true",
                 recurring_max_runs=values.get("recurring_max_runs"),
                 recurring_run_count=values.get("recurring_run_count"),
                 recurring_last_run=values.get("recurring_last_run"))
    try:
        if block["time"] and block["time"] != "now" and block["timezone"]:
            after = _now_utc()
            args = (block["time"], block["weekdays"], block["timezone"], after)
            block["next_occurrences"] = next_occurrences(*args)
            block["start_windows"] = start_windows(*args, recurring=block["recurring"])
    except (ViewError, ValueError):
        block["next_occurrences"] = []
        block["start_windows"] = []
    if block["time"] and block["time"] != "now" and not block["timezone"]:
        block["note"] = "No time zone stored: the hour follows the host that runs the queue."
    return block


def _row(task: dict, waits: Optional[dict] = None) -> dict:
    import solar_state

    values = _values(task)
    row = dict(id=task["id"], title=task["title"], status=task["status"], priority=task["priority"],
               recurring=bool(task["recurring"]), row_version=task["row_version"],
               updated=task["updated"] or task["created"], schedule=_schedule(values),
               revises_task_id=values.get("revises_task_id"))
    wait = (waits or {}).get(task["id"])
    if wait:
        row.update(solar_state.run_authorization_status(wait),
                   waiting_since=wait["since"], waiting_expires_at=wait["expires_at"])
    return row


def find_tasks(query: str = "", state: str = "", limit: int = 10) -> dict:
    import solar_state

    state = _LEGACY_STATE.get(state, state)
    if state and state not in solar_state.STATUSES:
        raise ViewError("invalid_arguments", f"state must be one of {', '.join(solar_state.STATUSES)}")
    terms = set(re.findall(r"\w+", query.casefold()))
    limit = max(1, min(limit, 50))
    with solar_state.read_session() as store:
        tasks = store.task_list(state or None)
    ranked = []
    for task in tasks:
        haystack = f"{task['id']} {task['title'] or ''}".casefold()
        matched = sum(1 for term in terms if term in haystack)
        if terms and not matched:
            continue
        ranked.append((-matched, task["updated"] or task["created"] or "", task))
    ranked.sort(key=lambda item: item[1], reverse=True)   # newest first ...
    ranked.sort(key=lambda item: item[0])                  # ... then best match first
    shown = ranked[:limit]
    with solar_state.read_session() as store:        # only the rows that are shown
        waits = {task["id"]: store.run_authorization_wait(task["id"])
                 for _, _, task in shown if task["status"] == "queued"}
    return dict(count=len(ranked), tasks=[_row(task, waits) for _, _, task in shown],
                truncated=len(ranked) > len(shown))


SHORT_ID_MIN = 8        # the shortest id prefix the approval notice shows (solar_state.Session.SHORT_ID_MIN)


def _resolve(store, task_id: str) -> dict:
    task = store.task_get(task_id)
    if task is not None:
        return task                                   # an exact id always wins
    rows = store.task_list()
    stems = [row for row in rows if Path(row.get("source_name") or "").stem == task_id]
    starts = []
    if len(task_id) >= SHORT_ID_MIN:
        # The short id of an approval notice: a prefix names a task only when exactly one id starts with it.
        # This read never grants anything, authorization still takes the full id.
        starts = [row for row in rows if row["id"].startswith(task_id)]
    # A file name and a short id that point at different tasks are a collision, not a choice.
    found = {row["id"]: row for row in stems + starts}
    if len(found) > 1:
        raise ViewError("task_ambiguous", f"{len(found)} tasks match {task_id}; give more characters")
    if not found:
        raise ViewError("task_not_found", f"no task {task_id}")
    return next(iter(found.values()))


def _sections_named(body: str, titles) -> list[dict]:
    return [item for item in capability_registry.sections(body)
            if item["level"] == 2 and item["title"] in titles]


def _without_sections(body: str, titles) -> str:
    for item in sorted(_sections_named(body, titles), key=lambda s: s["start"], reverse=True):
        body = body[:item["start"]] + body[item["start"] + len(item["text"]):]
    return body.rstrip() + "\n"


def _checkpoint(values: dict) -> dict | None:
    if "continuity_checkpoint" not in values:
        return None
    try:
        return runtime_views.task_checkpoint(values["continuity_checkpoint"])
    except ValueError:
        raise ViewError("checkpoint_invalid", "continuity_checkpoint must be a JSON object") from None


def _execution_result(task: dict, values: dict) -> dict | None:
    """The `## Result` the executor wrote to the task's execution log, if any.

    Only a regular file inside the runtime `task-logs` folder is read, and at most
    60 KB of it: the paths come from stored task fields, so they are not trusted.
    """
    import solar_runtime

    root = solar_runtime.runtime_dir("task-logs").resolve()
    for raw in (values.get("result_path"), task.get("log_path")):
        if not raw:
            continue
        try:
            path = Path(str(raw)).resolve(strict=True)
            if not path.is_file() or not path.is_relative_to(root):
                continue
            with path.open("rb") as stream:
                text = stream.read(_LIMIT_BYTES + 1).decode("utf-8", "replace")
        except (OSError, ValueError):
            continue
        found = [item for item in capability_registry.sections(text)
                 if item["level"] == 2 and item["title"] in ("Result", "Error")]
        if not found:
            continue
        # The outcome runs to the end of the log, as `execute_active` reads it
        # (RE_LOG_OUTCOME_SECTION, keep the two rules aligned): the provider's own reply
        # sits under it and may carry `## ` headings of its own. The cut is on bytes.
        body = text[found[0]["start"]:].encode("utf-8")[:_LIMIT_BYTES].decode("utf-8", "ignore")
        return dict(file=path.name, truncated=len(text.encode()) > _LIMIT_BYTES,
                    outcome=found[0]["title"].lower(), text=body)
    return None


def view_task(task_id: str, view: str = "detail", section: str = "",
              lock_timeout: Optional[float] = None, decision_key: str = "") -> dict:
    import solar_state

    if view not in _VIEWS:
        raise ViewError("invalid_arguments", f"view must be one of {', '.join(_VIEWS)}")
    if section and view != "instructions":
        raise ViewError("invalid_arguments", "section applies only to view=instructions")
    if decision_key and view != "continuation":
        raise ViewError("invalid_arguments", "decision_key applies only to view=continuation")
    session = (solar_state.read_session(timeout=lock_timeout) if lock_timeout is not None
               else solar_state.read_session())
    with session as store:
        task = _resolve(store, task_id)
        readiness = store.task_authorization_readiness(task["id"]) if view in ("detail", "status") else None
        if view == "usage":
            usage = store.task_token_usage(task["id"])
            result = dict(id=task["id"], row_version=task["row_version"], view=view, token_usage=usage)
            timing = store.task_input_timing(task["id"])
            if timing is not None:
                from token_usage import task_input_totals
                result.update(task_timing=timing, task_input_tokens=task_input_totals(usage, timing, task.get("provider")))
            return result
        if view == "continuation":
            # Read-only: no grant, task state or approval is touched, whatever the receipt says.
            wait = store.continuation_view(task["id"])
            if wait is None:
                raise ViewError("continuation_not_found", f"{task['id']} has no continuation")
            result = dict(id=task["id"], row_version=task["row_version"], view=view, continuation=wait)
            if decision_key:
                result["receipt"] = store.continuation_receipt(task["id"], decision_key)
            return result
        waiting_on = store.continuation_view(task["id"]) if view in ("detail", "status") else None
        input_wait = store.task_input_wait(task["id"]) if view in ("detail", "status") else None
        events = [dict(ts=r["ts"], from_status=r["from_status"], to_status=r["to_status"],
                       actor=r["actor"])
                  for r in store.conn.execute(
                      "SELECT ts, from_status, to_status, actor FROM task_events "
                      "WHERE task_id = ? ORDER BY seq", (task["id"],))]
        cancel_requested = store.cancellation_requested(task["id"])
        wait = store.run_authorization_wait(task["id"]) if readiness is not None else None
    values = _values(task)
    base = dict(id=task["id"], title=task["title"], status=task["status"],
                row_version=task["row_version"], view=view)
    if readiness is not None:
        base["readiness"] = readiness
        base.update(awaiting_approval=False, waiting_since=None, waiting_expires_at=None)
        if wait:
            base.update(solar_state.run_authorization_status(wait),
                        waiting_since=wait["since"], waiting_expires_at=wait["expires_at"])
            if wait["expired"]:
                readiness.update(next_operation=None,
                                 message="The run authorization wait expired. Refresh after the worker processes it.")
    body = task["body"] or ""
    if view == "detail":
        digest = solar_state.task_digest(task["status"], task["frontmatter"], body)
        detail = dict(base, priority=task["priority"], created=task["created"], updated=task["updated"],
                      object=task["object"], scope=task["scope"], effect=task["effect"],
                      schedule=_schedule(values), digest=digest,
                      approved_digest=values.get("approved_digest"),
                      risk=solar_state.run_risk(task["frontmatter"]),
                      revises_task_id=values.get("revises_task_id"),
                      archived_reason=values.get("archived_reason"),
                      views=list(_VIEWS))
        for key in _IDENTITY:
            if key in values:
                detail[key] = values[key]
        checkpoint = _checkpoint(values)
        if checkpoint is not None:
            # Recorded evidence, not a new verification or retry authority.
            detail["continuity_checkpoint"] = checkpoint
        if waiting_on is not None:
            detail["continuation"] = waiting_on
        if input_wait is not None:
            detail["input_wait"] = input_wait
        return detail
    if view == "instructions":
        text = _without_sections(body, _RUNTIME_SECTIONS)
        parsed = capability_registry.sections(text)
        if section:
            chosen = next((item for item in parsed if item["title"] == section), None)
            if chosen is None:
                titles = ", ".join(item["title"] for item in parsed) or "(none)"
                raise ViewError("unknown_section", f"Unknown section. Titles: {titles}")
            return dict(base, section=section, instructions=chosen["text"])
        if len(text.encode("utf-8")) > _LIMIT_BYTES:
            titles = [item["title"] for item in parsed]
            raise ViewError("too_large", "Instructions exceed 60 KB; read one section. Titles: "
                            + ", ".join(titles))
        return dict(base, instructions=text, sections=[item["title"] for item in parsed])
    if view == "config":
        hidden = {"id", "status", "continuity_checkpoint"}
        return dict(base, config={k: v for k, v in values.items() if k not in hidden},
                    schedule=_schedule(values))
    if view == "status":
        return dict(base, risk=solar_state.run_risk(task["frontmatter"]),
                    claimed_by=values.get("claimed_by"), claimed_at=values.get("claimed_at"),
                    **({"continuation": waiting_on} if waiting_on is not None else {}),
                    **({"input_wait": input_wait} if input_wait is not None else {}),
                    cancellation_requested=cancel_requested,
                    blocked_by_task_ids=values.get("blocked_by_task_ids"),
                    subtask_ids=values.get("subtask_ids"),
                    recurring=_schedule(values), recent_events=events[-10:])
    if view == "result":
        found = _sections_named(body, _RESULT_SECTIONS)
        logged = _execution_result(task, values)
        return dict(base, results=[dict(title=i["title"], text=i["text"]) for i in found],
                    execution_log=logged, recorded=bool(found) or logged is not None)
    if view == "error":
        found = _sections_named(body, _ERROR_SECTIONS)
        return dict(base, errors=[dict(title=i["title"], text=i["text"]) for i in found],
                    recorded=bool(found), error_status=task["status"] == "error")
    return dict(base, events=events[-100:], count=len(events))
