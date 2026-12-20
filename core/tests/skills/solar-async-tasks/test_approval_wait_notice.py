"""The notice for a task that waits for authorization, or whose wait ended.

It goes through the task notifier that already exists, to the configured chat only, with the title and
never the instructions, and it does not touch the task. The sender is a double that writes a log; no
chat is reached."""
import re
import os
import subprocess
import time
from pathlib import Path

import pytest

import solar_state
from queue_mirror import env_for

SCRIPTS = Path(__file__).resolve().parents[3] / "skills/solar-async-tasks/scripts"
SECRET = "SECRET-INSTRUCTIONS-MUST-NOT-LEAVE"


def fixture_env(tmp_path):
    workspace = tmp_path / "workspace"
    install = tmp_path / "install"
    sender = install / "core/skills/solar-telegram/scripts/send_telegram.sh"
    sender.parent.mkdir(parents=True)
    sender.write_text('#!/bin/bash\nprintf "%s|%s\\n" "${TELEGRAM_CHAT_ID:-}" "$1" >> "$SOLAR_WORKSPACE/sent.log"\n')
    sender.chmod(0o755)
    workspace.mkdir()
    (workspace / ".env").write_text("TELEGRAM_CHAT_ID=456\n")
    root = workspace / "sun/runtime/async-tasks"
    root.mkdir(parents=True)
    env = env_for(root, {**os.environ, "SOLAR_WORKSPACE": str(workspace), "SOLAR_ROOT": str(install),
                         "TELEGRAM_CHAT_ID": "456", "TELEGRAM_ALLOWED_CHAT_IDS": "456,999",
                         "TELEGRAM_BOT_TOKEN": "fake"})
    return workspace, root, env


FIXED_ID = "5a1b2c3d-0000-4000-8000-000000000001"      # no run of digits that could pass for a chat id


def waiting_task(origin=""):
    fields = [("title", '"Review the thing"')]
    if origin:
        fields.append(("origin_chat_id", f'"{origin}"'))
    with solar_state.session() as store:
        task_id = store.task_create(fields, f"\n# Review the thing\n\n{SECRET}\n", task_id=FIXED_ID)
        store.task_approve(task_id, expected_row_version=store.task_get(task_id)["row_version"], consent="client")
        return task_id, store.task_get(task_id)["row_version"]


def settle(sup, seconds=30):
    """The notices go out on the supervisor's own thread: wait for it, as the loop's next passes would."""
    thread = getattr(sup, "_announcer", None)
    if thread is not None:
        thread.join(seconds)
        assert not thread.is_alive()


def notify(task_id, mode, env):
    return subprocess.run(["bash", str(SCRIPTS / "notify_if_configured.sh"), task_id, mode], env=env,
                          text=True, capture_output=True, timeout=20)


@pytest.mark.parametrize("mode,words", [("--waiting", "Waiting for your approval"),
                                        ("--expired-draft", "back to draft"),
                                        ("--expired-skipped", "skipped")])
def test_each_notice_says_what_happened_and_nothing_else(tmp_path, mode, words):
    workspace, root, env = fixture_env(tmp_path)
    task_id, version = waiting_task()
    done = notify(task_id, mode, env)
    assert done.returncode == 0, done.stderr
    sent = (workspace / "sent.log").read_text()
    assert words in sent and "Review the thing" in sent and sent.startswith("456|")
    assert SECRET not in sent and task_id not in sent
    with solar_state.session() as store:                      # the task is as it was
        assert store.task_get(task_id)["row_version"] == version
        assert "notify_status" not in dict(store.task_get(task_id)["frontmatter"])


def _sent(workspace):
    return (workspace / "sent.log").read_text()


def test_the_waiting_notice_carries_a_short_id_and_the_expiry(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    env["SOLAR_APPROVAL_WAIT_HOURS"] = "72"
    task_id, _ = waiting_task()
    assert notify(task_id, "--waiting", env).returncode == 0
    sent = _sent(workspace)
    short = task_id[:8]
    assert f"Task: {short}" in sent and f"authorize task {short}" in sent
    assert task_id not in sent                                  # short, never the whole id
    assert re.search(r"Expires: \d{4}-\d{2}-\d{2} \d{2}:\d{2}", sent) and "the wait ends on its own" in sent
    assert "No expiry" not in sent
    assert str(workspace) not in sent and str(tmp_path) not in sent      # no paths


def test_the_deadline_is_the_supervisors_not_the_one_in_env_file(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    (workspace / ".env").write_text("TELEGRAM_CHAT_ID=456\nSOLAR_APPROVAL_WAIT_HOURS=0\n")
    env["SOLAR_APPROVAL_WAIT_HOURS"] = "72"                      # what the supervisor applies
    task_id, _ = waiting_task()
    assert notify(task_id, "--waiting", env).returncode == 0
    sent = _sent(workspace)
    assert "Expires: " in sent and "No expiry" not in sent
    (workspace / "sent.log").unlink()
    env["SOLAR_APPROVAL_WAIT_HOURS"] = "0"                       # and the other way round
    (workspace / ".env").write_text("TELEGRAM_CHAT_ID=456\nSOLAR_APPROVAL_WAIT_HOURS=72\n")
    assert notify(task_id, "--waiting", env).returncode == 0
    assert "No expiry" in _sent(workspace) and "Expires:" not in _sent(workspace)


def test_a_wait_that_never_expires_says_so(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    env["SOLAR_APPROVAL_WAIT_HOURS"] = "0"
    task_id, _ = waiting_task()
    assert notify(task_id, "--waiting", env).returncode == 0
    sent = _sent(workspace)
    assert "No expiry: this wait does not end on its own." in sent
    assert "Expires:" not in sent and f"Task: {task_id[:8]}" in sent


def test_the_waiting_notice_leaks_no_instructions(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    task_id, _ = waiting_task(origin="999")
    assert notify(task_id, "--waiting", env).returncode == 0
    sent = _sent(workspace)
    assert SECRET not in sent and "999" not in sent and "Review the thing" in sent


def test_the_short_id_grows_only_until_no_other_task_shares_it(tmp_path):
    fixture_env(tmp_path)
    with solar_state.session() as store:
        first = store.task_create([("title", '"A"')], "\nA\n", task_id="abcdef12a-0001")
        second = store.task_create([("title", '"B"')], "\nB\n", task_id="abcdef12b-0001")
        alone = store.task_create([("title", '"C"')], "\nC\n", task_id="zz")
        assert store.task_short_id(first) == "abcdef12a"        # one character past the shared 8
        assert store.task_short_id(second) == "abcdef12b"
        assert store.task_short_id(alone) == "zz"               # shorter than 8: the whole id
        with pytest.raises(solar_state.StateError):
            store.task_short_id("no-such-task")                 # never invents a prefix
        exact = store.task_create([("title", '"E"')], "\nE\n", task_id="abcdef12")
        assert store.task_short_id(exact) == "abcdef12"          # whole id: the exact id wins when resolved


def test_a_wait_that_cannot_be_read_still_notifies_without_a_made_up_deadline(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    with solar_state.session() as store:                         # a draft is not waiting: no wait to read
        task_id = store.task_create([("title", '"Draft"')], "\nDraft\n")
    assert notify(task_id, "--waiting", env).returncode == 0
    sent = _sent(workspace)
    assert "Expiry: not available right now" in sent
    assert "Expires:" not in sent and "No expiry" not in sent and f"Task: {task_id[:8]}" in sent


@pytest.mark.parametrize("mode", ["--expired-draft", "--expired-skipped"])
def test_the_end_of_wait_notices_are_unchanged(tmp_path, mode):
    workspace, root, env = fixture_env(tmp_path)
    task_id, _ = waiting_task()
    assert notify(task_id, mode, env).returncode == 0
    sent = _sent(workspace)
    assert "Task:" not in sent and "Expires" not in sent


def test_it_goes_to_the_configured_chat_never_to_the_one_the_task_names(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    task_id, _ = waiting_task(origin="999")                  # allowed, but not the configured chat
    assert notify(task_id, "--waiting", env).returncode == 0
    assert (workspace / "sent.log").read_text().startswith("456|")
    assert "999" not in (workspace / "sent.log").read_text()


def test_a_chat_that_is_not_allowed_receives_nothing(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    task_id, _ = waiting_task()
    env["TELEGRAM_ALLOWED_CHAT_IDS"] = "111"
    assert notify(task_id, "--waiting", env).returncode == 3          # says it went nowhere
    assert not (workspace / "sent.log").exists()


def test_an_unknown_mode_is_refused_and_sends_nothing(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    task_id, _ = waiting_task()
    assert notify(task_id, "--everything", env).returncode == 2
    assert not (workspace / "sent.log").exists()


def test_a_failed_send_reports_failure_and_leaves_the_task_alone(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    sender = Path(env["SOLAR_ROOT"]) / "core/skills/solar-telegram/scripts/send_telegram.sh"
    sender.write_text("#!/bin/bash\nexit 7\n")
    task_id, version = waiting_task()
    assert notify(task_id, "--waiting", env).returncode == 1
    with solar_state.session() as store:
        assert store.task_get(task_id)["row_version"] == version


# -- the supervisor announces, once ---------------------------------------------------------------

def test_the_supervisor_announces_a_wait_once_however_often_it_polls(rig, tmp_path, monkeypatch):
    install = tmp_path / "install"
    sender = install / "core/skills/solar-telegram/scripts/send_telegram.sh"
    sender.parent.mkdir(parents=True)
    sender.write_text('#!/bin/bash\nprintf "%s|%s\\n" "${TELEGRAM_CHAT_ID:-}" "$1" >> "$SOLAR_WORKSPACE/sent.log"\n')
    sender.chmod(0o755)
    (rig.workspace / ".env").write_text("TELEGRAM_CHAT_ID=456\n")
    for key, value in (("SOLAR_ROOT", str(install)), ("TELEGRAM_CHAT_ID", "456"),
                       ("TELEGRAM_ALLOWED_CHAT_IDS", "456"), ("TELEGRAM_BOT_TOKEN", "fake")):
        monkeypatch.setenv(key, value)
    task_id = rig.legacy("Needs approval")
    with solar_state.session() as store:                     # as the client flow leaves it
        store.task_return_to_draft(task_id, expected_row_version=store.task_get(task_id)["row_version"])
        store.task_approve(task_id, expected_row_version=store.task_get(task_id)["row_version"], consent="client")
    sup = rig.build()
    for _ in range(4):
        sup._fill()
        settle(sup)
    log = rig.workspace / "sent.log"
    text = log.read_text()
    assert text.count("Waiting for your approval") == 1 and text.startswith("456|") and "Needs approval" in text
    assert rig.status(task_id) == "queued"
    with solar_state.session() as store:
        assert [r["sent"] for r in store.audit_rows("approval_notice_result")] == [True]


def test_a_missing_sender_fails_without_touching_the_task(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    (Path(env["SOLAR_ROOT"]) / "core/skills/solar-telegram/scripts/send_telegram.sh").unlink()
    task_id, version = waiting_task()
    assert notify(task_id, "--waiting", env).returncode == 1
    with solar_state.session() as store:                      # the client's row_version is still good
        assert store.task_get(task_id)["row_version"] == version
        assert "notify_status" not in dict(store.task_get(task_id)["frontmatter"])


def test_a_failed_notice_is_recorded_and_not_retried(rig, tmp_path, monkeypatch):
    install = tmp_path / "install"
    sender = install / "core/skills/solar-telegram/scripts/send_telegram.sh"
    sender.parent.mkdir(parents=True)
    sender.write_text('#!/bin/bash\necho run >> "$SOLAR_WORKSPACE/attempts.log"\nexit 7\n')
    sender.chmod(0o755)
    for key, value in (("SOLAR_ROOT", str(install)), ("TELEGRAM_CHAT_ID", "456"),
                       ("TELEGRAM_ALLOWED_CHAT_IDS", "456"), ("TELEGRAM_BOT_TOKEN", "fake")):
        monkeypatch.setenv(key, value)
    task_id = rig.legacy("Needs approval")
    with solar_state.session() as store:
        store.task_return_to_draft(task_id, expected_row_version=store.task_get(task_id)["row_version"])
        store.task_approve(task_id, expected_row_version=store.task_get(task_id)["row_version"], consent="client")
    sup = rig.build()
    for _ in range(3):
        sup._fill()
        settle(sup)
    assert (rig.workspace / "attempts.log").read_text().count("run") == 1
    with solar_state.session() as store:
        assert [r["sent"] for r in store.audit_rows("approval_notice_result")] == [False]


def _queue_waiting(rig, title="Needs approval"):
    task_id = rig.legacy(title)
    with solar_state.session() as store:
        store.task_return_to_draft(task_id, expected_row_version=store.task_get(task_id)["row_version"])
        store.task_approve(task_id, expected_row_version=store.task_get(task_id)["row_version"], consent="client")
    return task_id


def _sender(tmp_path, monkeypatch, script, chat="456"):
    install = tmp_path / "install"
    sender = install / "core/skills/solar-telegram/scripts/send_telegram.sh"
    sender.parent.mkdir(parents=True)
    sender.write_text(script)
    sender.chmod(0o755)
    for key, value in (("SOLAR_ROOT", str(install)), ("TELEGRAM_CHAT_ID", chat),
                       ("TELEGRAM_ALLOWED_CHAT_IDS", chat), ("TELEGRAM_BOT_TOKEN", "fake")):
        monkeypatch.setenv(key, value)


def test_a_stuck_sender_never_holds_the_supervisor_and_is_ended_with_its_children(rig, tmp_path, monkeypatch):
    pidfile = tmp_path / "child.pid"
    _sender(tmp_path, monkeypatch, f'#!/bin/bash\nsleep 300 &\necho $! > "{pidfile}"\nwait\n')
    _queue_waiting(rig)
    sup = rig.build()
    sup.NOTIFY_TIMEOUT = 6.0                      # long enough for a loaded runner to start bash and write the pid
    started = time.monotonic()
    sup._fill()                                   # the claim finds the wait and the notice starts on its own thread
    assert time.monotonic() - started < 1.5       # a sender that hangs for seconds does not hold the pass
    settle(sup)
    pid_deadline = time.monotonic() + 5
    while not pidfile.exists() and time.monotonic() < pid_deadline:
        time.sleep(0.05)
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, 9)
        pytest.fail("the hung sender's child survived the timeout")
    with solar_state.session() as store:
        result = store.audit_rows("approval_notice_result")
        assert [(r["sent"], r["reason"]) for r in result] == [(False, "timeout")]


def test_a_notice_with_nowhere_to_go_is_not_recorded_as_sent(rig, tmp_path, monkeypatch):
    _sender(tmp_path, monkeypatch, "#!/bin/bash\nexit 0\n")
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", "111")           # the configured chat is not allowed
    _queue_waiting(rig)
    sup = rig.build()
    for _ in range(2):
        sup._fill()
        settle(sup)
    with solar_state.session() as store:
        result = store.audit_rows("approval_notice_result")
        assert [(r["sent"], r["reason"]) for r in result] == [(False, "not_configured")]


def test_stopping_the_supervisor_ends_a_notice_that_is_still_being_sent(rig, tmp_path, monkeypatch):
    import supervisor_support
    monkeypatch.setattr(supervisor_support.supervisor_mod.Supervisor, "NOTIFY_TIMEOUT", 120.0)
    pidfile = tmp_path / "child.pid"
    _sender(tmp_path, monkeypatch, f'#!/bin/bash\nsleep 300 &\necho $! > "{pidfile}"\nwait\n')
    _queue_waiting(rig)
    with rig.running() as sup:
        supervisor_support.wait_until(pidfile.exists, 30, what="the sender to start")
        child = int(pidfile.read_text())
    # the supervisor has drained: neither its sender nor the thread that waits for it may remain
    thread = getattr(sup, "_announcer", None)
    assert thread is None or not thread.is_alive()
    with solar_state.session() as store:
        result = store.audit_rows("approval_notice_result")
        assert [(r["sent"], r["reason"]) for r in result] == [(False, "supervisor_stopping")]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(child, 9)
        pytest.fail("the sender outlived the supervisor")


def test_a_stop_that_lands_after_a_notice_was_taken_starts_no_sender(rig, tmp_path, monkeypatch):
    """The stop falls between the thread taking a notice and starting its sender: the lock decides."""
    _sender(tmp_path, monkeypatch, '#!/bin/bash\necho run >> "$SOLAR_WORKSPACE/attempts.log"\n')
    _queue_waiting(rig)
    sup = rig.build()
    with solar_state.session() as store:
        store.task_claim_next_detail("w")                      # the claim finds the wait; no thread yet
    original = solar_state.Session.approval_notice_claim

    def taken_then_stop(self, ref):
        taken = original(self, ref)
        sup._stop_announcer()                                  # the supervisor starts leaving right now
        return taken

    monkeypatch.setattr(solar_state.Session, "approval_notice_claim", taken_then_stop)
    sup._send_notices()
    assert not (rig.workspace / "attempts.log").exists()       # no sender was started
    with solar_state.session() as store:
        assert store.audit_rows("approval_notice_result") == []          # nothing was tried ...
        assert len(store.audit_rows("approval_notice_released")) == 1
        assert len(store.approval_notices()) == 1                        # ... so the next supervisor sends it


def test_a_closing_supervisor_takes_no_notice_at_all(rig, tmp_path, monkeypatch):
    _sender(tmp_path, monkeypatch, '#!/bin/bash\necho run >> "$SOLAR_WORKSPACE/attempts.log"\n')
    _queue_waiting(rig)
    sup = rig.build()
    with solar_state.session() as store:
        store.task_claim_next_detail("w")
    sup._notice_closing = True
    sup._send_notices()
    assert not (rig.workspace / "attempts.log").exists()
    with solar_state.session() as store:
        assert store.audit_rows("approval_notice") == [] and len(store.approval_notices()) == 1


def test_a_notice_for_a_task_that_is_gone_is_not_sent(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    waiting_task()
    assert notify("no-such-task", "--waiting", env).returncode == 3
    assert not (workspace / "sent.log").exists()


def test_a_notice_without_a_task_id_is_not_sent_and_says_so(tmp_path):
    workspace, root, env = fixture_env(tmp_path)
    waiting_task()
    assert notify("", "--waiting", env).returncode == 3
    assert not (workspace / "sent.log").exists()


def test_stopping_the_supervisor_ends_the_failure_notice_it_was_sending(rig, tmp_path, monkeypatch):
    import supervisor_support
    mod = supervisor_support.supervisor_mod
    pidfile = tmp_path / "failure.pid"
    fake = tmp_path / "scripts"
    fake.mkdir()
    (fake / "notify_if_configured.sh").write_text(f'#!/bin/bash\nsleep 300 &\necho $! > "{pidfile}"\nwait\n')
    monkeypatch.setattr(mod, "HERE", fake)
    monkeypatch.setattr(mod.Supervisor, "FAILURE_NOTIFY_TIMEOUT", 120.0)
    sup = rig.build()
    sup._notify_failure("some-task")
    supervisor_support.wait_until(pidfile.exists, 30, what="the failure notice to start")
    child = int(pidfile.read_text())
    sup._stop_announcer()
    assert not sup._failure_sender.is_alive()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and supervisor_support.alive(child):
        time.sleep(0.05)
    assert not supervisor_support.alive(child), "the failure notice outlived the supervisor"
    sup._notify_failure("late-task")                          # after the stop nothing starts
    assert sup._failure_queue.empty()


def test_a_failure_notice_queued_as_the_sender_leaves_is_still_sent(rig, tmp_path, monkeypatch):
    import supervisor_support
    mod = supervisor_support.supervisor_mod
    done = tmp_path / "sent.txt"
    fake = tmp_path / "scripts"
    fake.mkdir()
    (fake / "notify_if_configured.sh").write_text(f'#!/bin/bash\necho "$1" >> "{done}"\n')
    monkeypatch.setattr(mod, "HERE", fake)
    monkeypatch.setattr(mod.Supervisor, "FAILURE_IDLE", 0.05)
    sup = rig.build()
    sup._notify_failure("first")
    supervisor_support.wait_until(lambda: done.exists(), 30, what="the first notice")
    supervisor_support.wait_until(lambda: sup._failure_sender is None, 30, what="the sender to leave")
    sup._notify_failure("second")                           # no sender is alive: a new one must start
    supervisor_support.wait_until(lambda: done.read_text().split() == ["first", "second"], 30,
                                  what="the second notice")
    sup._stop_announcer()


def test_failure_sender_allows_the_notifier_to_record_lock_timeout(rig, tmp_path, monkeypatch):
    """A real notifier behind a lock a live sender holds must record failure before its parent kills it.

    The lock is intentionally never released. Only its wait and the supervisor's deadlines
    are shortened: the real shell notifier, task state and process-group supervision still run.
    The sender is a local double; no provider, secret store or network service is used.
    """
    import supervisor_support
    from queue_mirror import seed
    from test_notify_delivery import task_file, _hold_lock

    _sender(tmp_path, monkeypatch, '#!/bin/bash\necho unexpected >> "$SOLAR_WORKSPACE/sent.log"\n')
    task_file(rig.task_root, 'error')
    seed(rig.task_root)
    holder = _hold_lock(tmp_path, rig.task_root / 'error' / 'delivery.md', 60)
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    monkeypatch.setenv('SOLAR_NOTIFY_LOCK_WAIT', '2')
    mod = supervisor_support.supervisor_mod
    # Keep the approval budget shorter than the lock wait: reusing it here must fail this test.
    monkeypatch.setattr(mod.Supervisor, 'NOTIFY_TIMEOUT', 1.0)
    monkeypatch.setattr(mod.Supervisor, 'FAILURE_NOTIFY_TIMEOUT', 8.0, raising=False)
    monkeypatch.setattr(mod.Supervisor, 'FAILURE_IDLE', 0.05)
    sup = rig.build()
    try:
        sup._notify_failure('delivery')
        thread = sup._failure_sender
        thread.join(12)
        assert not thread.is_alive(), 'failure sender did not finish its bounded wait'
        with solar_state.session() as store:
            fields = dict(store.task_get('delivery')['frontmatter'])
        assert fields.get('notify_error', '').strip().strip('"') == 'notify_lock_timeout', fields
        assert not (rig.workspace / 'sent.log').exists()
    finally:
        holder.kill()
        sup._stop_announcer()


def test_failure_notice_carries_the_run_that_failed(rig, tmp_path, monkeypatch):
    import supervisor_support
    mod = supervisor_support.supervisor_mod
    seen = tmp_path / 'env.txt'
    fake = tmp_path / 'scripts'
    fake.mkdir()
    (fake / 'notify_if_configured.sh').write_text(
        f'#!/bin/bash\necho "$1 $SOLAR_NOTIFY_EXPECT_RUN $SOLAR_NOTIFY_EXPECT_STATUS" >> "{seen}"\n')
    monkeypatch.setattr(mod, 'HERE', fake)
    monkeypatch.setattr(mod.Supervisor, 'FAILURE_IDLE', 0.05)
    sup = rig.build()
    try:
        sup._notify_failure('some-task', 'run-7')
        supervisor_support.wait_until(seen.exists, 5, what='the notifier to run')
        assert seen.read_text().split() == ['some-task', 'run-7', 'error']
    finally:
        sup._stop_announcer()


def test_failure_notice_deadline_still_ends_the_sender_process_group(rig, tmp_path, monkeypatch):
    import supervisor_support
    mod = supervisor_support.supervisor_mod
    pidfile = tmp_path / 'failure-deadline.pid'
    fake = tmp_path / 'scripts'
    fake.mkdir()
    (fake / 'notify_if_configured.sh').write_text(
        f'#!/bin/bash\nsleep 300 &\necho $! > "{pidfile}"\nwait\n')
    monkeypatch.setattr(mod, 'HERE', fake)
    monkeypatch.setattr(mod.Supervisor, 'FAILURE_NOTIFY_TIMEOUT', 1.0)
    monkeypatch.setattr(mod.Supervisor, 'FAILURE_IDLE', 0.05)
    sup = rig.build()
    try:
        sup._notify_failure('some-task')
        thread = sup._failure_sender
        supervisor_support.wait_until(pidfile.exists, 5, what='failure sender child')
        child = int(pidfile.read_text())
        thread.join(5)
        assert not thread.is_alive(), 'failure notice exceeded its deadline'
        supervisor_support.wait_until(lambda: not supervisor_support.alive(child), 5,
                                      what='failure sender child to end')
    finally:
        sup._stop_announcer()


def test_terminal_notice_budget_covers_the_unshortened_lock_wait():
    """The shortened subprocess regressions must not hide drift between the two budgets."""
    import re
    import supervisor_support
    mod = supervisor_support.supervisor_mod
    notifier = (SCRIPTS / 'notify_if_configured.sh').read_text()
    loop = re.search(r'for _ in \$\(seq 1 "\$\{SOLAR_NOTIFY_LOCK_WAIT:-(\d+)\}"\); do.*?\n\s*sleep 1\n', notifier, re.S)
    assert loop, 'review the lock-wait budget when its loop changes'
    assert mod.Supervisor.NOTIFY_TIMEOUT == 30.0  # approval-notice contract stays unchanged
    assert mod.Supervisor.FAILURE_NOTIFY_TIMEOUT >= int(loop[1]) + mod.Supervisor.NOTIFY_TIMEOUT
