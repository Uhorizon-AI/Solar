"""status_router.sh: the Providers block follows the configured priority, and a run whose task
is over is not reported as in flight."""
from __future__ import annotations

import os
import sys
import uuid
import subprocess
from pathlib import Path

import pytest

import solar_state
from router_open_runs import open_runs

SCRIPT = Path(__file__).resolve().parents[3] / "skills" / "solar-router" / "scripts" / "status_router.sh"


def _start(rid, **extra):
    return {"event": "start", "router_id": rid, "ts": "2026-10-28T16:55:34+00:00", **extra}


def test_open_runs_skips_terminal_tasks_and_closed_runs():
    statuses = {"task_a": "cancelled", "task_b": "active", "gen-c": "completed"}
    rows = [
        _start("r-cancelled", task_id="task_a"),
        _start("r-active", task_id="task_b"),
        _start("r-by-request", request_id="task_gen-c"),
        _start("r-unknown-task", task_id="task_gone"),
        _start("r-no-task", request_id="telegram-1"),
        _start("r-ended", task_id="task_other"),
        {"event": "end", "router_id": "r-ended"},
    ]
    result = open_runs(rows, statuses.get)
    assert set(result) == {"r-active", "r-unknown-task", "r-no-task"}


@pytest.fixture
def status_env(isolated_runtime, tmp_path, monkeypatch):
    ws = isolated_runtime.workspace
    (ws / "AGENTS.md").write_text("# test\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("codex", "claude", "agy", "agent"):
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", SOLAR_WORKSPACE=str(ws))
    for key in ("SOLAR_ROUTER_PROVIDER_PRIORITY", "SOLAR_AI_PROVIDER_PRIORITY"):
        env.pop(key, None)
    env["_STUB_BIN"] = str(bin_dir)
    # The dry run imports the adapters (Python 3.10+) with the interpreter the router uses.
    env["SOLAR_AI_ROUTER_PYTHON"] = sys.executable
    return env


def _run_status(env, *args):
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60)


def _providers_block(out: str) -> list[str]:
    block = out.split("Providers:")[1].split("In-flight:")[0]
    return [line.strip() for line in block.splitlines() if line.strip()]


def test_providers_block_lists_every_configured_provider(status_env):
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "codex,claude,agy,agent"
    proc = _run_status(status_env)
    names = [line.split(":")[0].lstrip("- ") for line in _providers_block(proc.stdout)]
    assert names == ["codex", "claude", "agy", "agent"], proc.stdout + proc.stderr
    assert "- agent: OK" in proc.stdout


def test_providers_block_follows_priority_override(status_env):
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "agent, codex"
    proc = _run_status(status_env)
    names = [line.split(":")[0].lstrip("- ") for line in _providers_block(proc.stdout)]
    assert names == ["agent", "codex"], proc.stdout + proc.stderr


def test_failing_provider_is_listed_without_script_missing_note(status_env):
    os.remove(Path(status_env["_STUB_BIN"]) / "claude")
    status_env["PATH"] = status_env["_STUB_BIN"] + ":/usr/bin:/bin"
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "codex,claude"
    proc = _run_status(status_env)
    block = _providers_block(proc.stdout)
    assert "- claude: FAIL" in block and "- codex: OK" in block, proc.stdout
    assert "not available" not in proc.stdout


def _too_old_python():
    """The system python3 when it predates 3.10 (macOS ships 3.9); skip where there is none."""
    old = Path("/usr/bin/python3")
    probe = subprocess.run([str(old), "-c", "import sys; print(sys.version_info >= (3, 10))"],
                           capture_output=True, text=True) if old.exists() else None
    if probe is None or probe.stdout.strip() != "False":
        pytest.skip("no Python older than 3.10 on this machine")
    return old


def test_dry_run_uses_the_router_python_when_python3_is_incompatible(status_env):
    _too_old_python()
    status_env["PATH"] = status_env["_STUB_BIN"] + ":/usr/bin:/bin"  # python3 here is the old one
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "codex,claude"
    block = _providers_block(_run_status(status_env).stdout)
    assert "- codex: OK" in block and "- claude: OK" in block, block


def test_dry_run_names_the_cause_when_the_interpreter_is_too_old(status_env):
    old = _too_old_python()
    status_env["SOLAR_AI_ROUTER_PYTHON"] = str(old)
    version = subprocess.run([str(old), "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                             capture_output=True, text=True).stdout.strip()
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "codex"
    diagnose = SCRIPT.parent / "diagnose_router.sh"
    proc = subprocess.run(["bash", str(diagnose), "--dry-run"], env=status_env, capture_output=True,
                          text=True, timeout=60)
    assert "- codex: FAIL" in proc.stdout
    assert "the adapters need Python 3.10+" in proc.stdout and f"this is {version}" in proc.stdout and "Traceback" not in proc.stdout + proc.stderr


def test_dry_run_reports_the_real_import_error_on_a_compatible_python(status_env, tmp_path):
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        "import sys\n"
        "class _Block:\n"
        "    def find_spec(self, name, path=None, target=None):\n"
        "        if name == 'providers':\n"
        "            raise ModuleNotFoundError(\"No module named 'providers'\")\n"
        "sys.meta_path.insert(0, _Block())\n")
    status_env["PYTHONPATH"] = str(hook)
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "codex"
    diagnose = SCRIPT.parent / "diagnose_router.sh"
    proc = subprocess.run(["bash", str(diagnose), "--dry-run"], env=status_env, capture_output=True,
                          text=True, timeout=60)
    assert "- codex: FAIL" in proc.stdout
    assert "ModuleNotFoundError" in proc.stdout and "No module named 'providers'" in proc.stdout
    assert "Python 3.10" not in proc.stdout  # the interpreter is fine; do not blame its version


def _make_task(task_id, final):
    """A real task in the store, driven to `final` through allowed transitions."""
    with solar_state.session() as store:
        store.task_create([("title", f'"{task_id}"')], "body", status="queued", task_id=task_id)
        if final == "cancelled":
            store.task_cancel(task_id)
        else:
            with solar_state._transaction(store.conn) as conn:
                conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (final, task_id))


@pytest.mark.parametrize("final", sorted(solar_state.TERMINAL_STATUSES))
@pytest.mark.parametrize("ts", ["2026-10-28T16:55:34Z", "2026-10-28T16:55:34+00:00", "2026-10-28T16:55:34"])
def test_terminal_task_run_is_not_in_flight(status_env, final, ts):
    task_id = str(uuid.uuid4())
    _make_task(task_id, final)
    with solar_state.session() as store:
        # The executor's real request id: task_ + the id task_create() generated; no task_id field.
        store.audit_append(_start("dead0000-aaaa", request_id=f"task_{task_id}", ts=ts, user_id="solar-async-tasks"))
        store.audit_append(_start("live0000-bbbb", request_id="telegram-1", ts=ts))
    out = _run_status(status_env).stdout
    in_flight = out.split("In-flight:")[1].split("Last ")[0]
    assert "dead0000" not in in_flight
    assert "live0000" in in_flight and "started unknown" not in in_flight
    last = out.split("Last ")[1]
    assert any("dead0000" in l and "(interrupted)" in l for l in last.splitlines()), last
    assert any("live0000" in l and "(in-flight)" in l for l in last.splitlines()), last
    assert _run_status(status_env, "--stale-count-all").stdout.strip() == "1"
    assert _run_status(status_env, "--stale-count", "--max-age-hours", "100000").stdout.strip() == "1"


def test_no_deprecation_warning_even_when_promoted_to_error(status_env):
    with solar_state.session() as store:
        store.audit_append(_start("live0000-bbbb", request_id="telegram-1"))
    status_env["PYTHONWARNINGS"] = "error::DeprecationWarning"
    proc = _run_status(status_env)
    assert proc.returncode == 0 and "Traceback" not in proc.stderr, proc.stderr


def test_open_runs_ignores_attempt_before_the_task_was_claimed_again():
    rows = [_start("old-attempt", task_id="t", ts="2026-10-28T10:00:00+00:00"),
            _start("new-attempt", task_id="t", ts="2026-10-28T12:00:01+00:00")]
    result = open_runs(rows, lambda t: "active", lambda t: "2026-10-28T12:00:00Z")
    assert set(result) == {"new-attempt"}


def test_executor_request_id_maps_to_the_task(monkeypatch):
    """The real executor sends request_id=task_<id>; run_task_id must undo exactly that."""
    import sys
    sys.path.insert(0, str(Path(SCRIPT).parents[2] / "solar-async-tasks" / "scripts"))
    import json as _json
    import execute_active
    from router_open_runs import run_task_id
    seen = {}

    def fake_run(argv, input=None, **kw):
        seen["payload"] = _json.loads(input)
        return subprocess.CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(execute_active, "run_managed", fake_run)
    try:
        execute_active.call_router(Path("router.py"), "abc-123", "prompt", None)
    except Exception:
        pass
    assert seen["payload"]["request_id"] == "task_abc-123"
    assert run_task_id({"request_id": seen["payload"]["request_id"]}) == "abc-123"


def test_requeued_task_old_run_is_not_in_flight_but_new_attempt_is(status_env):
    task_id = str(uuid.uuid4())
    with solar_state.session() as store:
        store.task_create([("title", '"retry"')], "body", status="queued", task_id=task_id)
        with solar_state._transaction(store.conn) as conn:
            conn.execute("UPDATE tasks SET status = 'active' WHERE id = ?", (task_id,))
            conn.execute("INSERT INTO task_events (task_id, ts, from_status, to_status, actor) "
                         "VALUES (?, '2099-01-01T00:00:00Z', 'queued', 'active', 'test')", (task_id,))
        store.audit_append(_start("oldattem-1111", request_id=f"task_{task_id}", ts="2026-10-28T10:00:00+00:00"))
        store.audit_append(_start("newattem-2222", request_id=f"task_{task_id}", ts="2099-01-01T00:00:05+00:00"))
    out = _run_status(status_env).stdout
    in_flight = out.split("In-flight:")[1].split("Last ")[0]
    assert "oldattem" not in in_flight and "newattem" in in_flight
    last = out.split("Last ")[1]
    assert any("oldattem" in l and "(interrupted)" in l for l in last.splitlines()), last
    assert _run_status(status_env, "--stale-count-all").stdout.strip() == "1"


def test_providers_block_explains_when_diagnosis_reports_nothing(status_env):
    # diagnose_router.sh refuses to run without AGENTS.md at the workspace root.
    os.remove(Path(status_env["SOLAR_WORKSPACE"]) / "AGENTS.md")
    out = _run_status(status_env).stdout
    assert "no provider reported" in _providers_block(out)[0]


def test_retry_inside_the_same_second_keeps_only_the_newest_run():
    # The audit has microseconds, task events whole seconds: the claim reads 10:00:00Z for a
    # reactivation at 10:00:00.900, so "started < claimed" alone keeps the old run.
    rows = [_start("old", task_id="t", ts="2026-10-28T10:00:00.100000+00:00"),
            _start("new", task_id="t", ts="2026-10-28T10:00:00.950000+00:00")]
    result = open_runs(rows, lambda t: "active", lambda t: "2026-10-28T10:00:00Z")
    assert set(result) == {"new"}


def test_requeued_task_that_is_not_active_has_no_run_in_flight():
    rows = [_start("r", task_id="t")]
    for status in ("queued", "draft", "planned", "blocked"):
        assert open_runs(rows, lambda t, s=status: s) == {}, status
    assert set(open_runs(rows, lambda t: None)) == {"r"}


def test_older_open_run_is_dropped_when_the_newest_run_already_ended():
    rows = [_start("old", task_id="t"), _start("new", task_id="t"), {"event": "end", "router_id": "new"}]
    assert open_runs(rows, lambda t: "active") == {}


def test_single_old_run_before_the_latest_claim_is_not_open():
    # Alone, so only the claim comparison can drop it (no newer run supersedes it).
    rows = [_start("old", task_id="t", ts="2026-10-28T10:00:00.100000+00:00")]
    assert open_runs(rows, lambda t: "active", lambda t: "2026-10-28T10:00:05Z") == {}
    assert set(open_runs(rows, lambda t: "active", lambda t: "2026-10-28T09:59:59Z")) == {"old"}


def test_last_executions_sort_by_time_across_timestamp_formats(status_env):
    with solar_state.session() as store:
        # As strings "…:00Z" > "…:00+00:00", yet the +00:00 one is the later instant.
        store.audit_append(_start("earlier0-1111", request_id="a", ts="2026-10-28T10:00:00Z"))
        store.audit_append(_start("later00-2222", request_id="b", ts="2026-10-28T10:00:00.500000+00:00"))
    last = _run_status(status_env).stdout.split("Last ")[1]
    assert last.index("later00-") < last.index("earlier0"), last


@pytest.mark.parametrize("value", ["abc", "-1", "1.5"])
def test_last_rejects_a_non_integer(status_env, value):
    proc = _run_status(status_env, "--last", value)
    assert proc.returncode == 2 and "--last needs" in proc.stderr and "Traceback" not in proc.stderr


def test_last_limits_the_listing(status_env):
    with solar_state.session() as store:
        for i in range(3):
            store.audit_append(_start(f"run{i}0000-x", request_id=f"r{i}", ts=f"2026-10-28T10:00:0{i}+00:00"))
    last = _run_status(status_env, "--last", "2").stdout.split("Last 2 executions:")[1]
    assert last.count("router=") == 2 and "run20000" in last and "run00000" not in last


def test_status_lists_github_network_per_client(status_env):
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "codex"
    proc = _run_status(status_env)
    assert "GitHub network" in proc.stdout and "codex:" in proc.stdout.split("GitHub network")[1], proc.stdout


def test_status_reads_the_gh_config_dir_from_the_workspace_env(status_env, tmp_path):
    status_env["SOLAR_ROUTER_PROVIDER_PRIORITY"] = "agy"
    status_env.pop("SOLAR_ROUTER_GH_CONFIG_DIR", None)
    out = _run_status(status_env).stdout.split("GitHub network")[1]
    assert "❌ agy" in out, out
    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    (gh_dir / "hosts.yml").write_text("github.com: {}\n")
    (Path(status_env["SOLAR_WORKSPACE"]) / ".env").write_text(f'SOLAR_ROUTER_GH_CONFIG_DIR="{gh_dir}"\n')
    out = _run_status(status_env).stdout.split("GitHub network")[1]
    assert "✅ agy" in out, out


def test_github_network_comes_after_in_flight(status_env):
    """`solar status --verbose` keeps the first 20 lines: tasks in flight must not be pushed out."""
    out = _run_status(status_env).stdout
    assert out.index("In-flight:") < out.index("GitHub network")
