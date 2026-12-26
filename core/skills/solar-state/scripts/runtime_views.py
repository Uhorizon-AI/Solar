"""Console rows. They come from the views in state.sqlite, not from index.sqlite."""
from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

_PATHS_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "solar-paths" / "scripts"
_STATE_SCRIPTS = Path(__file__).resolve().parent.parent.parent / "solar-state" / "scripts"
if str(_PATHS_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_PATHS_SCRIPTS))
if str(_STATE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_STATE_SCRIPTS))

import solar_runtime  # noqa: E402
import solar_state  # noqa: E402

FRESH_SECONDS = 120
STALE_SECONDS = 86400
TASK_STATES = ('drafts', 'queued', 'active', 'error', 'completed', 'cancelled')
PAGE_SIZE = 40
_AUDIT_INDEX = {}


def runtime_dir(*parts):
    """Framework machine state. Never inside the workspace."""
    return solar_runtime.runtime_dir(*parts)


def display_path(path, workspace):
    """Workspace-relative when it is inside the workspace, absolute otherwise."""
    try:
        return str(Path(path).relative_to(workspace))
    except ValueError:
        return str(path)


def iso(timestamp=None):
    return datetime.fromtimestamp(time.time() if timestamp is None else timestamp, timezone.utc).isoformat()


def epoch(value):
    try:
        if isinstance(value, (float, int)) or str(value).isdigit():
            return float(value)
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def fields(text):
    """Parse the scalar frontmatter contract used by the task executor."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != '---':
        raise ValueError('Missing task frontmatter')
    data = {}
    for line in lines[1:]:
        if line.strip() == '---':
            return data
        key, sep, value = line.partition(':')
        if sep and key and not key[0].isspace():
            data[key.strip()] = value.strip().strip('"').strip("'")
    raise ValueError('Unclosed task frontmatter')


def issue(component, cause_code, detail='', path='', state='warning', observed_at=None):
    return dict(component=component, cause_code=cause_code, cause=detail or cause_code,
                detail=detail, path=str(path), state=state, observed_at=observed_at)


def result_summary(text, data):
    for heading in ('Execution Error', 'Error', 'Result', 'Resultado'):
        match = re.search(r'^## '+heading+r'\s*\n(.*?)(?=^## |\Z)', text, re.M | re.S)
        if match:
            return ' '.join(match.group(1).split())[:500]
    return str(data.get('summary') or data.get('description') or '')[:500]


def artifacts(text, data):
    """Expose only paths explicitly recorded as outputs, never guessed artifacts."""
    result = []
    for key in ('artifact', 'artifact_path', 'output_file', 'output_path', 'artifacts'):
        if data.get(key):
            result.append(data[key])
    for section in re.findall(r'^## (?:Result|Resultado|Artifacts|Artefactos)\s*\n(.*?)(?=^## |\Z)', text, re.M | re.S):
        result.extend(re.findall(r'\[[^\]]+\]\(([^)]+)\)', section))
    # The execution log's Result may contain nested headings. Only explicit
    # output statements count as produced artifacts, not arbitrary source paths.
    for line in text.splitlines():
        if re.search(r'(guardad[oa] en|saved (?:to|at)|output(?: file)?|artefact[os]*|artifact[ s]*)', line, re.I):
            result.extend(re.findall(r'`((?:sun/|planets/|/)[^`]+)`', line))
    return list(dict.fromkeys(result))


_STATUS_FOLDER = {
    'draft': 'drafts', 'queued': 'queued', 'active': 'active',
    'error': 'error', 'completed': 'completed', 'cancelled': 'cancelled',
}


def read_tasks(workspace):
    """Tasks whose status the console shows. Planned and archived stay out.

    A runtime that is not sqlite is a problem, not a reason to scan files.
    """
    jobs, problems = [], []
    try:
        with solar_state.session() as store:
            tasks = store.task_list()
    except solar_state.StateError as exc:
        return [], [issue('tasks', 'state_unavailable', str(exc), solar_state.db_path(), 'problems')]
    db = solar_state.db_path()
    for task in tasks:
        state = _STATUS_FOLDER.get(task['status'])
        if state is None:
            continue
        data = {key: solar_state.value_of(rest) for key, rest in task['frontmatter']}
        created = task.get('created') or data.get('created')
        updated = task.get('updated') or created
        log_text = ''
        log_path = task.get('log_path')
        if log_path:
            log = Path(log_path)
            try:
                log_text = log.read_text(encoding='utf-8')
                log_id = re.search(r'^- task_id: (.+)$', log_text, re.M)
                if log_id and log_id.group(1) != task['id']:
                    log_text = ''
            except FileNotFoundError:
                pass
            except OSError as exc:
                problems.append(issue('task log', 'record_unreadable', str(exc), log))
        used = re.search(r'^- provider_used: (.+)$', log_text, re.M)
        provider = data.get('provider_used') or (used.group(1) if used else None)
        body = task.get('body') or ''
        created_epoch = epoch(created)
        jobs.append(dict(
            id=task['id'], title=task.get('title') or data.get('title') or task['id'],
            state=state, source='task',
            summary=result_summary(log_text, data) or result_summary(body, data),
            timestamp=updated, created_at=created,
            provider=provider, provider_requested=data.get('provider') or task.get('provider'),
            origin=data.get('origin_channel') or task.get('origin_channel'),
            origin_thread_id=data.get('origin_thread_id') or task.get('origin_thread_id'),
            artifacts=artifacts(body + '\n' + log_text, data),
            file=display_path(db, workspace),
            recurring=str(data.get('recurring') or '').lower() == 'true',
            recurring_run_count=data.get('recurring_run_count'),
            recurring_last_run=data.get('recurring_last_run'),
            stale=state == 'drafts' and created_epoch is not None and time.time() - created_epoch > STALE_SECONDS,
            log_path=str(log_path) if log_path else None,
        ))
    jobs.sort(key=lambda row: epoch(row['timestamp']) or 0, reverse=True)
    return jobs, problems


def _audit_lines_from_tail(path, wanted):
    """Read only as far back as needed to assemble the requested page."""
    with path.open('rb') as stream:
        end = stream.seek(0, 2)
        buffer = b''
        rows = []
        ids = set()
        while end > 0 and len(ids) < wanted:
            size = min(65536, end)
            end -= size
            stream.seek(end)
            buffer = stream.read(size) + buffer
            parts = buffer.splitlines()
            if end and parts:
                buffer = parts.pop(0)
            else:
                buffer = b''
            for raw in reversed(parts):
                rows.append(raw.decode('utf-8', errors='replace'))
                try:
                    rid = json.loads(raw).get('router_id')
                    if rid:
                        ids.add(rid)
                except (ValueError, AttributeError):
                    pass
        return list(reversed(rows))


def audit_counts(path=None):
    """Count start and failed-end rows. Invalid lines cannot sit in the base."""
    del path
    try:
        with solar_state.session() as store:
            rows = store.audit_rows()
    except solar_state.StateError:
        return dict(total=0, errors=0, invalid=0)
    total = errors = 0
    for row in rows:
        if row.get('event') == 'start':
            total += 1
        elif row.get('event') == 'end' and row.get('status') in ('error', 'failed'):
            errors += 1
    return dict(total=total, errors=errors, invalid=0)


def read_router(workspace, limit=PAGE_SIZE, offset=0, state=None):
    if state:
        wanted = offset + limit
        window = max(wanted * 2, PAGE_SIZE)
        while True:
            candidates, problems = read_router(workspace, window, 0)
            matches = [row for row in candidates if (
                'completed' if row['state'] == 'success' else
                'error' if row['state'] == 'failed' else row['state']) == state]
            if len(matches) >= wanted or len(candidates) < window:
                return matches[offset:wanted], problems
            window *= 2
    records, problems = {}, []
    db = solar_state.db_path()
    try:
        with solar_state.session() as store:
            lines = store.audit_lines()
    except solar_state.StateError as exc:
        return [], [issue('router audit', 'state_unavailable', str(exc), db, 'problems')]
    for number, line in enumerate(lines, 1):
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or not row.get('router_id'):
                raise ValueError('Missing router_id')
            item = records.setdefault(row['router_id'], {})
            item.update(row)
            if row.get('event') == 'start':
                item['started_at'] = row.get('ts')
            elif row.get('event') == 'end':
                item['ended_at'] = row.get('ts')
        except ValueError as exc:
            problems.append(issue('router audit', 'record_invalid', f'Tail record {number}: {exc}', db))
    runs = []
    for rid, data in records.items():
        ended = bool(data.get('ended_at'))
        metadata = data.get('metadata') if isinstance(data.get('metadata'), dict) else {}
        stamp = data.get('ended_at') or data.get('started_at')
        age = time.time()-(epoch(stamp) or 0)
        result = data.get('result') if isinstance(data.get('result'), dict) else {}
        summary = str(data.get('error') or data.get('intention') or data.get('decision_kind') or '')
        timeout = re.search(r'timed out after ([0-9.]+) seconds', summary)
        if timeout:
            summary = 'Execution timed out after ' + timeout.group(1) + ' seconds'
        runs.append(dict(
            id=rid, title=data.get('request_id') or rid, source='router',
            state=data.get('status', 'unknown') if ended else ('active' if age <= FRESH_SECONDS else 'unverified'),
            summary=summary[:500],
            timestamp=stamp, provider=data.get('provider'), user_id=data.get('user_id'),
            origin=data.get('channel') or metadata.get('origin_channel'),
            artifacts=result.get('artifacts') if isinstance(result.get('artifacts'), list) else [],
            history_turns=data.get('history_turns'), summary_used=data.get('summary_used'),
            duration_ms=data.get('duration_ms'), stale=not ended and age > FRESH_SECONDS,
            file=display_path(db, workspace),
        ))
    runs.sort(key=lambda row: epoch(row['timestamp']) or 0, reverse=True)
    return runs[offset:offset + limit], problems


def snapshot(workspace):
    started = time.time()
    tasks, task_problems = read_tasks(workspace)
    runs, router_problems = read_router(workspace)
    audit = audit_counts()
    problems = task_problems + router_problems
    components = []
    gateway = runtime_dir('gateway') / 'env.fail'
    try:
        raw = gateway.read_text(encoding='utf-8')
        data = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
        failed = epoch(data.get('failed_at'))
        components.append(dict(component='gateway', state='problems', cause_code='gateway_failure',
            cause=data.get('reason') or 'Recorded gateway failure', detail=data.get('reason') or '', observed_at=iso(failed) if failed else None,
            attempts=data.get('attempts'), exhausted=data.get('exhausted') == '1',
            next_retry_at=iso(epoch(data['next_retry_at'])) if epoch(data.get('next_retry_at')) else None,
            stale=failed is None or started-failed > STALE_SECONDS, path=display_path(gateway, workspace)))
    except FileNotFoundError:
        components.append(issue('gateway', 'gateway_unverified', 'No recent gateway probe', state='unverified'))
    except (OSError, ValueError) as exc:
        problems.append(issue('gateway record', 'record_invalid', str(exc), gateway))
    db = solar_state.db_path()
    try:
        with solar_state.session() as store:
            data = store.continuity_get()
        if not isinstance(data, dict):
            components.append(issue('continuity', 'continuity_unverified', 'No continuity record', state='unverified'))
        else:
            updated = epoch(data.get('updated_at'))
            stale = updated is None or started-updated > STALE_SECONDS
            components.append(dict(component='continuity', state='stale' if stale else 'observed', cause_code='continuity_state',
                cause=str(data.get('active_task') or 'No active intention'), detail='', observed_at=data.get('updated_at'),
                stale=stale, path=display_path(db, workspace)))
    except solar_state.StateError as exc:
        problems.append(issue('continuity', 'state_unavailable', str(exc), db, 'problems'))
    storage_ok = not any(row['state'] == 'problems' for row in problems)
    try:
        with solar_state.session() as store:
            counted = store.console_task_counts()
    except solar_state.StateError:
        counted = {}
    task_states = {state: int((counted.get(state) or {}).get('n') or 0) for state in TASK_STATES}
    components.insert(0, dict(component='storage', state='healthy' if storage_ok else 'problems',
        cause_code='storage_readable' if storage_ok else 'storage_unreadable',
        cause='Tasks and the router audit are readable' if storage_ok else 'The state is not readable', detail='',
        observed_at=iso(), path=str(runtime_dir())))
    components.extend(problems)
    status = 'problems' if any(c['state']=='problems' for c in components) else 'unverified' if any(c['state']=='unverified' for c in components) else 'healthy'
    checked = time.time()
    return dict(workspace=str(workspace), solar_root=os.environ.get('SOLAR_ROOT', str(Path(__file__).resolve().parents[4])),
        checked_at=iso(checked), fresh_until=iso(checked+FRESH_SECONDS),
        health=dict(status=status, storage_ok=storage_ok, checked_at=iso(checked), fresh_until=iso(checked+FRESH_SECONDS), components=components),
        tasks=tasks[:PAGE_SIZE], executions=runs,
        activity=sorted(tasks+runs, key=lambda row: epoch(row['timestamp']) or 0, reverse=True)[:PAGE_SIZE],
        counts=dict(tasks=sum(task_states.values()), executions=audit['total'],
                    errors=task_states.get('error', 0) + audit['errors'],
                    recurring=sum(int((row or {}).get('recurring') or 0) for row in counted.values()),
                    task_states=task_states),
        working=sum(row['state']=='active' for row in tasks+runs),
    )


def activity_page(workspace, source='', state='', offset=0, limit=PAGE_SIZE):
    tasks, _ = read_tasks(workspace)
    if state:
        tasks = [row for row in tasks if row['state'] == state]
    runs, _ = read_router(workspace, limit=offset + limit + 1, state=state or None)
    items = tasks if source == 'task' else runs if source == 'router' else tasks + runs
    items.sort(key=lambda row: epoch(row['timestamp']) or 0, reverse=True)
    return dict(items=items[offset:offset + limit], offset=offset, limit=limit,
                has_more=len(items) > offset + limit)


def _duration(value):
    if value is None or value == '':
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _average(total, count):
    if not count:
        return None
    return round(total / count)


_CONTEXT_KEYS = ('workspace_id', 'agent', 'planet', 'responsibility', 'agent_contract')
_CONFIGURATION_KEYS = ('scheduled_time', 'scheduled_weekdays', 'scheduled_timezone', 'recurring',
                       'recurring_max_runs', 'resources',
                       'cleanup_required', 'cleanup_timeout')


def task_checkpoint(raw):
    """Decode a stored checkpoint without verifying its recorded effects."""
    try:
        checkpoint = json.loads(raw) if raw is not None else None
    except (TypeError, json.JSONDecodeError):
        checkpoint = None
    if not isinstance(checkpoint, dict):
        raise ValueError('continuity_checkpoint must be a JSON object')
    return checkpoint


def _frontmatter_values(task):
    """Readable frontmatter pairs as a dict. Malformed entries are skipped.

    Raises ValueError when the frontmatter is not a list at all.
    """
    pairs = task.get('frontmatter')
    if not isinstance(pairs, (list, tuple)):
        raise ValueError('frontmatter is not a list')
    values = {}
    for pair in pairs:
        if (isinstance(pair, (list, tuple)) and len(pair) == 2 and isinstance(pair[0], str)
                and (pair[1] is None or isinstance(pair[1], str))):
            values[pair[0]] = solar_state.value_of(pair[1])
    return values


def task_context_fields(task):
    """Curated context of a task. Raises ValueError when the checkpoint is invalid."""
    values = _frontmatter_values(task)
    result = {key: values[key] for key in _CONTEXT_KEYS if key in values}
    if 'continuity_checkpoint' in values:
        result['continuity_checkpoint'] = task_checkpoint(values['continuity_checkpoint'])
    return result


def task_configuration_fields(task):
    """Stored schedule and resource configuration; only keys that are stored."""
    values = _frontmatter_values(task)
    return {key: values[key] for key in _CONFIGURATION_KEYS if key in values}


def console_task_detail(store, task_id, full=False):
    """One task for the console, read only. None when the id does not exist.

    A checkpoint or frontmatter that cannot be read is reported as a stable
    `context_error` code for this task only. With `full`, the complete row is
    added; if the frontmatter cannot be decoded the row keeps it as stored text.
    """
    row = store.conn.execute('SELECT * FROM tasks WHERE id = ?', (task_id,)).fetchone()
    if row is None:
        return None
    task = dict(row)
    try:
        task['frontmatter'] = json.loads(task['frontmatter'])
    except (TypeError, ValueError):
        pass
    result = {'id': task_id, 'context': None, 'context_error': None, 'configuration': {}}
    result['token_usage'] = store.task_token_usage(task_id)
    timing = store.task_input_timing(task_id)
    if timing is not None:
        import token_usage
        result['task_timing'] = timing
        result['task_input_tokens'] = token_usage.task_input_totals(result['token_usage'], timing, row['provider'])
    if not isinstance(task.get('frontmatter'), (list, tuple)):
        result['context_error'] = 'frontmatter_unreadable'
    else:
        result['configuration'] = task_configuration_fields(task)
        try:
            result['context'] = task_context_fields(task)
        except ValueError:
            result['context_error'] = 'checkpoint_invalid'
    if full:
        result['record'] = task
    return result


def _console_token_groups(store, router_ids=None):
    """Reuse the canonical projection; lists expose counters, never raw evidence.

    Run rows are matched by router_id, not by task (which can have multiple runs).
    """
    import token_usage
    tasks, runs = {}, {}
    sql = "SELECT DISTINCT task_id FROM token_attempts"
    args = ()
    if router_ids is not None:
        if not router_ids:
            return tasks, runs
        sql += " WHERE router_id IN (" + ",".join("?" for _ in router_ids) + ")"
        args = tuple(router_ids)
    for row in store.conn.execute(sql, args):
        usage = store.task_token_usage(row[0])
        tasks[row[0]] = usage
        by_router = {}
        for attempt in usage['attempts']:
            key = attempt.get('router_id')
            if key and (router_ids is None or key in router_ids):
                by_router.setdefault(key, []).append(attempt)
        for key, attempts in by_router.items():
            runs[key] = token_usage.project(attempts)['subtotals']
    return tasks, runs


def console_tasks(store):
    """Every task, including archived and planned, plus history and subtasks.

    Reads the tables. Does not touch the v4 views.
    """
    tasks = []
    import token_usage
    usage_by_task, _ = _console_token_groups(store)
    input_tasks = {row[0] for row in store.conn.execute("SELECT DISTINCT task_id FROM task_input_questions")}
    last_runs = {}
    for run in _console_execution_ends(store):
        if run.get('task_id'):
            last_runs[run['task_id']] = run
    by_status = {}
    # What the worker will refuse is read from the stored approval itself, so a queued
    # task shows it right after an upgrade, before any poll, and a rename does not hide it.
    unapproved = {row['id']: row['reason'] for row in store.tasks_unapproved()}
    authorization_waits = {wait['task_id']: wait for wait in store.run_authorization_waits()}
    rows = store.conn.execute(
        "SELECT id, status, title, provider, origin_channel, created, updated, "
        "completed_at, recurring, parent_task_id, notify_when, "
        "CASE WHEN json_valid(tasks.frontmatter) THEN "
        " (SELECT json_extract(j.value, '$[1]') FROM json_each(tasks.frontmatter) AS j "
        "  WHERE json_extract(j.value, '$[0]') = 'revises_task_id') END AS revises "
        "FROM tasks ORDER BY updated DESC, id"
    ).fetchall()
    for row in rows:
        item = dict(
            id=row['id'], status=row['status'], title=row['title'], provider=row['provider'],
            channel=row['origin_channel'], created_at=row['created'], updated_at=row['updated'],
            completed_at=row['completed_at'], recurring=bool(row['recurring']),
            parent_id=row['parent_task_id'],
            revises_task_id=solar_state.value_of(row['revises']) or None,
        )
        usage = usage_by_task.get(row['id'])
        item['token_groups'] = usage['subtotals'] if usage is not None else []
        last = last_runs.get(row['id'], {})
        item['duration_ms'] = last.get('duration_ms')
        item['duration_source'] = last.get('duration_source')
        has_lifecycle = row['notify_when'] and not row['recurring'] and row['status'] in (
            'active', 'completed', 'error', 'cancelled', 'archived')
        if row['id'] in input_tasks or has_lifecycle:
            timing = store.task_input_timing(row['id'])
            if timing is not None:
                item['task_timing'] = {key: timing[key] for key in ('elapsed_ms', 'active_ms', 'waiting_ms', 'other_ms')}
                item['task_timing']['has_wait'] = bool(timing['waits'])
                item['task_input_tokens'] = token_usage.task_input_totals(usage, timing, row['provider']) if usage else None
        if row['id'] in unapproved:
            item['approval_digest_mismatch'] = dict(reason=unapproved[row['id']])
        if row['id'] in authorization_waits:
            item.update(solar_state.run_authorization_status(authorization_waits[row['id']]))
        tasks.append(item)
        bucket = by_status.setdefault(item['status'], {'n': 0, 'recurring': 0})
        bucket['n'] += 1
        if item['recurring']:
            bucket['recurring'] += 1
    links = [dict(row) for row in store.conn.execute(
        "SELECT parent_id, child_id, subtask_key FROM task_links ORDER BY parent_id, subtask_key")]
    plans = [dict(parent_id=row['parent_id'], plan=row['plan']) for row in store.conn.execute(
        "SELECT parent_id, plan FROM subtask_plans ORDER BY parent_id")]
    history = [dict(row) for row in store.conn.execute(
        "SELECT task_id, ts, from_status, to_status, actor FROM task_events ORDER BY ts, seq")]
    return dict(tasks=tasks, by_status=by_status, links=links, plans=plans, history=history,
                statuses=list(solar_state.STATUSES),
                transitions=[list(pair) for pair in solar_state.TRANSITIONS])


_WAIT_KINDS = (
    ("blocked_by_dependency", "dependency"),
    ("provider_capacity", "provider"),
    ("global_capacity", "capacity"),
    ("scope_conflict", "resource"),
    ("exclusive_needs_idle", "capacity"),
    ("blocked_by_exclusive", "capacity"),
    ("drain_barrier", "capacity"),
    ("maintenance", "recovery"),
    ("parent_revoked", "recovery"),
    # not resources or capacity: the task itself is not ready (schedule, approval, cancellation, access)
    ("cancellation_requested", "other"),
    ("occurrence_already_ran", "other"),
    ("recurring_without_schedule", "other"),
    ("outside_schedule", "other"),
    ("schedule_invalid", "other"),
    ("task_unreadable", "other"),
    ("subtask_synthesis_uncertain", "recovery"),
    ("approval_digest_mismatch", "other"),
    ("awaiting_approval", "authorization"),
    ("approval_wait_expired", "authorization"),
    ("absent", "other"),
    ("legacy", "other"),
    ("mismatch", "other"),
    ("access_policy_invalid", "other"),
)


def wait_kind(reason):
    """The console's family for a claim reason: dependency, resource, provider, capacity or
    recovery. Anything else (schedule, approval, cancellation) is `other`."""
    if not reason:
        return None
    text = str(reason)
    if text in ("absent", "legacy", "mismatch", "parent_revoked", "subtask_authorization_required",
                "awaiting_approval", "approval_wait_expired"):
        return "authorization"
    if text.startswith("resource:"):
        return "resource"
    for prefix, kind in _WAIT_KINDS:
        if text == prefix:
            return kind
    return "other"          # never null: an unknown reason is still shown, as "other"


def console_capacity(store, supervisor=None):
    """Places in use, what runs at once, why the rest waits, and the applied configuration.

    `supervisor` is what the resident supervisor published (its blocked executions are the
    `recovery` waits). Reads only: the applied revision comes from the state, the proposal file is
    only compared with it."""
    policy = store.async_policy()
    status = store.async_policy_status()
    titles = {row['id']: row['title'] for row in store.conn.execute("SELECT id, title FROM tasks")}
    running = []
    for row in store.reservations():
        running.append(dict(
            id=row['task_id'], title=titles.get(row['task_id']), provider=row.get('provider') or None,
            access=row.get('access_class'), legacy=bool(row.get('legacy_active')),
            phase=row.get('phase') or 'running',
            since=row.get('claimed_at'), attached=row.get('owner_pid') is not None,
            lease_expires_at=row.get('lease_expires_at')))
    waiting = []
    by_kind = {}
    for item in store.queue_waits():
        kind = wait_kind(item['reason'])
        if kind is None:
            continue
        by_kind[kind] = by_kind.get(kind, 0) + 1
        entry = dict(id=item['id'], title=titles.get(item['id']), reason=item['reason'], kind=kind)
        if item['reason'] in ('awaiting_approval', 'approval_wait_expired'):
            entry.update(since=item.get('since'), expires_at=item.get('expires_at'))
        waiting.append(entry)
    recovery = []
    if isinstance(supervisor, dict):
        for entry in supervisor.get('blocked') or []:
            recovery.append(dict(id=entry.get('task_id'), title=titles.get(entry.get('task_id')),
                                 reason=entry.get('reason'), detail=entry.get('detail'), since=entry.get('since')))
        if recovery:
            by_kind['recovery'] = by_kind.get('recovery', 0) + len(recovery)
    proposal = dict(status['proposal'])
    return dict(
        capacity=dict(used=len(running), global_capacity=policy['global_capacity'],
                      provider_capacity=policy['provider_capacity'],
                      simultaneous=len(running), free=max(policy['global_capacity'] - len(running), 0)),
        running=running, waiting=waiting, wait_counts=by_kind, recovery=recovery,
        configuration=dict(
            applied=dict(revision=policy['revision'], global_capacity=policy['global_capacity'],
                         provider_capacity=policy['provider_capacity'],
                         exclusive_wait_seconds=policy['exclusive_wait_seconds'],
                         enabled_reader_profiles=policy['enabled_reader_profiles'],
                         applied_at=policy.get('applied_at'), applied_by=policy.get('applied_by')),
            proposal=dict(present=proposal.get('present'), error=proposal.get('error'),
                          digest=proposal.get('digest')),
            pending=bool(status['pending']), differences=status['differences']))


def _audit_body(raw):
    try:
        body = json.loads(raw)
    except json.JSONDecodeError:
        body = {}
    return body if isinstance(body, dict) else {}


def _router_key(column, body):
    key = column if column else body.get("router_id")
    text = str(key).strip() if key not in (None, "") else ""
    return text or None


def _execution_identity(start, end):
    """Channel and user_id are on the start. An end with no start is channel other.

    user_id falls back to the end only when that start row does not exist.
    """
    if start is None:
        return "other", end.get("user_id")
    channel = str(start.get("channel") or "").strip() or "other"
    return channel, start.get("user_id")


def _execution_duration(start, end):
    """Prefer the measured clock; historical wall-clock differences are labelled."""
    if end.get('status') == 'reconciled':
        return None, None
    measured = _duration(end.get('duration_ms'))
    if measured is not None and measured >= 0:
        return measured, 'measured'
    # An explicit but invalid measurement must not silently turn into a valid one.
    if end.get('duration_ms') not in (None, '') or not start:
        return None, None
    try:
        first = datetime.fromisoformat(str(start.get('ts')).replace('Z', '+00:00'))
        last = datetime.fromisoformat(str(end.get('ts')).replace('Z', '+00:00'))
        if first.tzinfo is None or last.tzinfo is None or last < first:
            return None, None
        return int((last - first).total_seconds() * 1000), 'timestamps'
    except (TypeError, ValueError, OverflowError):
        return None, None


def _console_execution_ends(store):
    """Shared read-only execution identity and duration projection for Console."""
    starts = {}
    start_counts = {}
    for ts, router_id, raw in store.conn.execute(
            "SELECT ts, router_id, row FROM audit WHERE event = 'start' ORDER BY seq").fetchall():
        body = _audit_body(raw)
        body["ts"] = ts or body.get("ts")
        key = _router_key(router_id, body)
        if key:
            start_counts[key] = start_counts.get(key, 0) + 1
            if key not in starts:
                starts[key] = body
    ends = []
    for ts, router_id, raw in store.conn.execute(
            "SELECT ts, router_id, row FROM audit WHERE event = 'end' ORDER BY seq").fetchall():
        body = _audit_body(raw)
        body["ts"] = ts or body.get("ts")
        key = _router_key(router_id, body)
        channel, user_id = _execution_identity(starts.get(key) if key else None, body)
        body["duration_ms"], body["duration_source"] = _execution_duration(
            starts.get(key) if start_counts.get(key) == 1 else None, body)
        if not body.get("task_id") and start_counts.get(key) == 1:
            body["task_id"] = starts[key].get("task_id")
        body["router_id"] = key
        body["channel"] = channel
        body["user_id"] = user_id
        ends.append(body)
    return ends


def console_executions(store):
    """End events, grouped. Reconciled durations stay out of every average.

    Every end is counted once in both breakdowns. Missing provider identities
    go to other; other is last in both lists. Reconciled rows count toward the
    totals but never the measured averages. Channel and user_id are read from
    the start row with the same router_id.
    """
    ends = _console_execution_ends(store)
    providers = {}
    no_provider_failed = {'n': 0, 'duration_ms': 0, 'duration_n': 0}
    reconciled_n = 0
    by_status = {}
    channels = {}
    channel_durations = {}
    days = {}
    user_ids = set()
    for body in ends:
        status = str(body.get('status') or '')
        by_status[status] = by_status.get(status, 0) + 1
        provider = str(body.get('provider') or '').strip()
        channel = body.get("channel") or "other"
        channels[channel] = channels.get(channel, 0) + 1
        day = str(body.get('ts') or '')[:10]
        if len(day) == 10:
            days[day] = days.get(day, 0) + 1
        user_id = body.get('user_id')
        if user_id not in (None, ''):
            user_ids.add(str(user_id))
        duration = (_duration(body.get('duration_ms'))
                    if body.get('duration_source') == 'measured' else None)
        if duration is not None and status != 'reconciled':
            channel_time = channel_durations.setdefault(channel, {'total': 0, 'count': 0})
            channel_time['total'] += duration
            channel_time['count'] += 1
        if status == 'reconciled':
            reconciled_n += 1
        if not provider and status == 'failed':
            no_provider_failed['n'] += 1
            if duration is not None:
                no_provider_failed['duration_ms'] += duration
                no_provider_failed['duration_n'] += 1
        bucket = providers.setdefault(provider or 'other', {'n': 0, 'duration_ms': 0, 'duration_n': 0})
        bucket['n'] += 1
        if duration is not None:
            bucket['duration_ms'] += duration
            bucket['duration_n'] += 1
    provider_rows = [
        {'provider': name, 'n': bucket['n'],
         'avg_duration_ms': _average(bucket['duration_ms'], bucket['duration_n'])}
        for name, bucket in sorted(providers.items(), key=lambda item: (item[0] == "other", item[0]))
    ]
    _, token_groups = _console_token_groups(store, {b.get('router_id') for b in ends[-20:] if b.get('router_id')})
    recent = [
        {'ts': body.get('ts'), 'status': body.get('status'), 'provider': body.get('provider') or None,
         'channel': body.get('channel'), 'duration_ms': _duration(body.get('duration_ms')),
         'token_groups': token_groups.get(body.get('router_id'), []),
         'duration_source': body.get('duration_source')}
        for body in ends[-20:]
    ]
    return dict(
        total=len(ends),
        by_status=by_status,
        no_provider=dict(
            failed=no_provider_failed['n'],
            failed_avg_duration_ms=_average(no_provider_failed['duration_ms'], no_provider_failed['duration_n']),
            reconciled=reconciled_n,
        ),
        providers=provider_rows,
        channels=[{'channel': name, 'n': n,
                   'avg_duration_ms': _average(channel_durations.get(name, {}).get('total', 0),
                                               channel_durations.get(name, {}).get('count', 0))}
                  for name, n in sorted(channels.items(), key=lambda item: (item[0] == "other", item[0]))],
        days=[{'day': day, 'n': n} for day, n in sorted(days.items())],
        first=ends[0]['ts'] if ends else None,
        last=ends[-1]['ts'] if ends else None,
        user_id_values=len(user_ids),
        recent=recent,
    )


def console_continuity(store):
    data = store.continuity_get()
    return data if isinstance(data, dict) else None


def console_mandate_events(store):
    """Counts per mandate. The mode is not in this table."""
    out = {}
    rows = store.conn.execute(
        "SELECT mandate, ts, stream FROM delegation_events ORDER BY ts, seq"
    ).fetchall()
    for row in rows:
        item = out.setdefault(row['mandate'], {'events': 0, 'shadow': 0, 'first': None, 'last': None})
        item['events'] += 1
        if row['stream'] == 'shadow':
            item['shadow'] += 1
        if item['first'] is None:
            item['first'] = row['ts']
        item['last'] = row['ts']
    return out


def console_last_activity(store):
    def latest(sql):
        row = store.conn.execute(sql).fetchone()
        return row[0] if row and row[0] else None
    return dict(
        router=latest("SELECT MAX(ts) FROM audit"),
        tasks=latest("SELECT MAX(ts) FROM task_events"),
        mandates=latest("SELECT MAX(ts) FROM delegation_events"),
    )
