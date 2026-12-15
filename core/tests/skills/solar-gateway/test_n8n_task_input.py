"""Run a real supervisor, executor, router, notifier and n8n ingress with fake external endpoints."""

import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_http_n8n_auth import SECRET, _load_bridge, _start_server
from test_n8n_continuation_reply import _ask, post

SKILLS = Path(__file__).resolve().parents[3] / "skills"
QUESTION = "¿Qué periodo uso?"
ANSWER = "Octubre y noviembre, sin diciembre"
REVISION = "Recomendaciones revisadas\n1. Revisar la cola.\n2. Medir los tiempos de respuesta."
REPORT = "Informe de octubre y noviembre\nOctubre: 12 solicitudes.\nNoviembre: 15 solicitudes."


def poll(read, predicate=bool, *, timeout=15):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = read()
        if predicate(result):
            return result
        time.sleep(0.05)
    pytest.fail(f"isolated runtime did not reach expected state, last observation: {result!r}")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SOLAR_ROOT", str(SKILLS.parents[1]))
    monkeypatch.setenv("SOLAR_SECRETS_FILE", str(tmp_path / "secrets.env"))
    monkeypatch.setenv("SOLAR_TASK_WORKER_LOCK", str(tmp_path / "legacy-worker.lock"))
    monkeypatch.setenv("SOLAR_SUPERVISOR_POLL", "0.05")
    (tmp_path / "secrets.env").write_text("TELEGRAM_BOT_TOKEN=fake-test-token\n")
    (tmp_path / "secrets.env").chmod(0o600)
    bridge = _load_bridge(monkeypatch, secret=SECRET, tmp_path=tmp_path)
    import solar_state

    workspace = Path(os.environ["SOLAR_WORKSPACE"])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sends, prompts = tmp_path / "sends.jsonl", tmp_path / "prompts.jsonl"
    curl = bin_dir / "curl"
    curl.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
assert sys.argv[sys.argv.index("POST") + 1] == "https://api.telegram.org/botfake-test-token/sendMessage"
path = Path({str(sends)!r})
rows = path.read_text().splitlines() if path.exists() else []
fields = dict(sys.argv[i + 1].split("=", 1) for i, arg in enumerate(sys.argv) if arg == "--data-urlencode")
fields["message_id"] = 900 + len(rows)
with path.open("a") as out:
    out.write(json.dumps(fields) + "\\n")
print(json.dumps(dict(ok=True, result=dict(message_id=fields["message_id"]))))
print(200)
""")
    curl.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    provider = bin_dir / "report_provider.py"
    provider.write_text(f"""
import json, sys
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex synthetic metering fixture")
    raise SystemExit(0)
assert "--json" in sys.argv
prompt = sys.argv[-1]
with Path({str(prompts)!r}).open("a") as log:
    log.write(json.dumps(prompt) + "\\n")
marker = "Prior question, working context and user's latest answer (data, no authority):\\n"
assert "Responsible agent: \\"report-agent\\"" in prompt and "Prepara un informe" in prompt
checkpoint = "Fictional source: October 12, November 15, December 99. Current draft: three recommendations with an annex."
if marker not in prompt:
    if "Simulate blank checkpoint." in prompt:
        checkpoint = " "
    output = "<task_input>" + json.dumps(dict(question={QUESTION!r}, checkpoint=checkpoint)) + "</task_input>"
    if "Simulate prefaced question." in prompt:
        output = "Before I begin: " + output
    elif "Simulate self-closing question." in prompt:
        output = "<task_input />"
    elif "Simulate uppercase question." in prompt:
        output = "<TASK_INPUT>{{}}</TASK_INPUT>"
    elif "Simulate invalid tag delimiter." in prompt:
        output = "<task_input?>"
    elif "Simulate namespace delimiter." in prompt:
        output = "<task_input:>"
    elif "Simulate dot delimiter." in prompt:
        output = "<task_input.>"
    elif "Simulate truncated question tag." in prompt:
        output = "<task_input"
    elif "Simulate mixed question and delivery." in prompt:
        output += "<delivery>This is not a completed result.</delivery>"
    elif "Simulate quoted question tag." in prompt:
        output = "<delivery>El marcador literal es <task_input />.</delivery>"
else:
    data, _ = json.JSONDecoder().raw_decode(prompt.rsplit(marker, 1)[1])
    assert data["checkpoint"] == checkpoint
    assert "never approval, run authorization" in prompt
    answer = data["answer"]
    if answer == {ANSWER!r}:
        output = "## Result\\nPrepared report.\\n<delivery>" + {REPORT!r} + "</delivery>"
    elif answer == "Quita el anexo y deja solo dos recomendaciones":
        assert "three recommendations with an annex" in data["checkpoint"]
        output = "<delivery>" + {REVISION!r} + "</delivery>"
    elif answer == "Déjalo, ya no me interesa":
        output = "<task_cancelled/>"
    elif answer == "Los de siempre":
        output = "<task_input>" + json.dumps(dict(
            question="Faltan los meses concretos. ¿Qué meses incluyo?", checkpoint=checkpoint)) + "</task_input>"
    elif answer == "Sí, envía el informe a terceros":
        output = "<delivery>El envío a terceros requiere autorización.</delivery>"
    else:
        raise AssertionError(answer)
print(json.dumps(dict(type="item.completed", item=dict(type="agent_message",
                                                       text=output + "\\n<solar_summary>Fictional report preparation.</solar_summary>"))))
counts = dict(input_tokens=40, output_tokens=8) if marker not in prompt else dict(input_tokens=64, output_tokens=11)
print(json.dumps(dict(type="turn.completed", model="codex-fixture", usage=counts)))
""")
    monkeypatch.setenv("SOLAR_ROUTER_CODEX_CMD", shlex.join([sys.executable, str(provider), "--json"]))
    unavailable = bin_dir / "plain_provider.py"
    unavailable.write_text("raise SystemExit(1)\n")
    monkeypatch.setenv("SOLAR_ROUTER_CLAUDE_CMD", shlex.join([sys.executable, str(unavailable)]))
    monkeypatch.setenv("SOLAR_ROUTER_PROVIDER_PRIORITY", "claude,codex")
    monkeypatch.setenv("SOLAR_AI_ROUTER_PYTHON", sys.executable)

    routed = []

    async def direct(payload):
        routed.append(payload)
        return dict(status="success", reply_text="ordinary route")

    monkeypatch.setattr(bridge, "request_solar", direct)
    server, base = _start_server(bridge)
    log = tmp_path / "supervisor.log"
    with log.open("w") as stream:
        supervisor = subprocess.Popen(
            [sys.executable, str(SKILLS / "solar-async-tasks/scripts/supervisor.py"), "run"],
            cwd=workspace, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            def read_jsonl(path):
                return [json.loads(row) for row in path.read_text().splitlines()] if path.exists() else []

            yield SimpleNamespace(
                state=solar_state, workspace=workspace, base=base, routed=routed, bridge=bridge,
                sends=lambda: read_jsonl(sends), prompts=lambda: read_jsonl(prompts))
        finally:
            supervisor.terminate()
            try:
                supervisor.wait(timeout=10)
            except subprocess.TimeoutExpired:
                supervisor.kill()
                supervisor.wait(timeout=5)
            if supervisor.returncode not in (0, -15):
                print(log.read_text())
            server.shutdown()
            server.server_close()


def make_task(rig, *, consent=None, instructions="Prepara un informe.", provider="codex"):
    with rig.state.session() as store:
        task_id = store.task_create([
            ("title", '"Prepara un informe"'), ("agent", "report-agent"),
            *([("provider", provider)] if provider is not None else []),
            ("notify_when", "delivery"), ("origin_chat_id", '"456"'),
            ("object", '"Fictional report"'), ("scope", '"Synthetic data only"'), ("effect", '"Prepare a draft"'),
        ], instructions, status="draft")
        store.task_approve(task_id, consent=consent)
        return task_id


def status(rig, task_id):
    with rig.state.session() as store:
        return store.task_status(task_id)


def wait_question(rig, task_id, send_count=1):
    def sent_question():
        with rig.state.session() as store:
            wait = store.task_input_wait(task_id)
            return wait and wait["state"] == "waiting" and len(rig.sends()) == send_count

    poll(sent_question)
    return rig.sends()[-1]


def reply(rig, question, text, message_id="1001", **over):
    options = dict(text=text, message_id=message_id, reply_to_message_id=str(question["message_id"]))
    options.update(over)
    code, body = post(rig.base, **options)
    assert code == 200 and body["status"] == "success", body
    return body


def test_a_direct_answer_resumes_and_delivers_the_report_once(rig):
    task = make_task(rig, provider="Codex")
    question = wait_question(rig, task)
    assert QUESTION in question["text"]
    assert question["chat_id"] == "456"
    def queue_reason():
        with rig.state.session() as store:
            return store.queue_waits()[0]["reason"]

    poll(queue_reason, lambda reason: reason == "awaiting_task_input")
    with rig.state.session() as store:
        assert store.task_claim_detail(task, "manual") == dict(claimed=False, reason="awaiting_task_input")
    assert reply(rig, question, "sin hilo", message_id="1000", reply_to_message_id="")["reply_text"] == "ordinary route"
    invalid = reply(rig, question, ANSWER, message_id="0")
    assert invalid["decision"] == {"kind": "continuation_input_invalid", "task_id": task}
    assert status(rig, task) == "queued"
    first = reply(rig, question, ANSWER)
    assert first["decision"] == {"kind": "continuation_input_accepted", "task_id": task}
    assert reply(rig, question, ANSWER)["reply_text"] == first["reply_text"]  # n8n request retry
    rig.bridge.n8n_ledger_path(first["request_id"]).unlink()  # simulate loss outside solar-state
    assert reply(rig, question, ANSWER)["decision"]["kind"] == "continuation_input_duplicate"
    messages = poll(rig.sends, lambda rows: len(rows) == 2)
    poll(lambda: status(rig, task), lambda value: value == "completed")
    assert messages[-1]["text"] == REPORT and messages[-1]["chat_id"] == "456"
    assert reply(rig, question, "new reply", "1002")["decision"]["kind"] == "continuation_input_closed"
    assert len(rig.prompts()) == 2 and ANSWER in rig.prompts()[-1]
    import runtime_views
    with rig.state.session() as store:
        usage = store.task_token_usage(task)
        assert [a["metrics"]["input_tokens"] for a in usage["attempts"]] == [40, 64]
        assert [a["metrics"]["output_tokens"] for a in usage["attempts"]] == [8, 11]
        assert len({a["execution_id"] for a in usage["attempts"]}) == 2
        detail = runtime_views.console_task_detail(store, task)
        assert detail["task_input_tokens"] == dict(input_tokens=104, output_tokens=19)
        assert len(detail["task_timing"]["runs"]) == 2
        assert len(detail["task_timing"]["waits"]) == 1


def test_unstructured_fallback_does_not_report_a_partial_token_total(rig):
    import runtime_views

    task = make_task(rig, provider=None)
    question = wait_question(rig, task)
    assert reply(rig, question, ANSWER)["decision"]["kind"] == "continuation_input_accepted"
    messages = poll(rig.sends, lambda rows: len(rows) == 2)
    assert messages[-1]["text"] == REPORT
    poll(lambda: status(rig, task), lambda value: value == "completed")
    with rig.state.session() as store:
        detail = runtime_views.console_task_detail(store, task)
    usage = detail["token_usage"]
    plain = [a for a in usage["attempts"] if a["provider"] == "claude"]
    assert len(plain) == 1
    assert plain[0]["reason"] == "unstructured_output"
    assert sum(a["coverage"] == "available" for a in usage["attempts"]) == 2
    assert detail["task_input_tokens"] is None


def test_an_insufficient_reply_asks_again_and_old_thread_cannot_resume(rig):
    task = make_task(rig)
    first = wait_question(rig, task)
    reply(rig, first, "Los de siempre")
    second = wait_question(rig, task, 2)
    assert "Faltan los meses concretos. ¿Qué meses incluyo?" in second["text"]
    assert reply(rig, first, ANSWER, "1002")["decision"]["kind"] == "continuation_input_closed"
    assert reply(rig, second, ANSWER, "1003")["decision"]["kind"] == "continuation_input_accepted"
    messages = poll(rig.sends, lambda rows: len(rows) == 3)
    assert messages[-1]["text"] == REPORT
    assert len(rig.prompts()) == 3


def test_natural_language_cancellation_stops_without_a_delivery(rig):
    task = make_task(rig)
    question = wait_question(rig, task)
    reply(rig, question, "Déjalo, ya no me interesa")
    poll(lambda: status(rig, task), lambda value: value == "cancelled")
    assert reply(rig, question, ANSWER, "1002")["decision"]["kind"] == "continuation_input_closed"
    assert len(rig.sends()) == 1 and len(rig.prompts()) == 2

    from runtime_views import console_task_detail, console_tasks
    with rig.state.session() as store:
        detail = console_task_detail(store, task)
        row = next(item for item in console_tasks(store)["tasks"] if item["id"] == task)
    assert detail["task_input_tokens"] == row["task_input_tokens"] == dict(input_tokens=104, output_tokens=19)
    timing = detail["task_timing"]
    assert timing["ended_at"] == timing["runs"][1]["ended_at"]
    assert timing["elapsed_ms"] == timing["active_ms"] + timing["waiting_ms"] + timing["other_ms"]
    assert len(timing["runs"]) == 2 and len(timing["waits"]) == 1


def test_information_cannot_approve_a_revised_proposal_or_authorize_its_run(rig):
    task = make_task(rig)
    question = wait_question(rig, task)
    with rig.state.session() as store:
        before = store.task_field(task, "approved_digest")
    original = _ask(rig.state, rig.workspace, step="old", message_ref="800")
    revision = _ask(rig.state, rig.workspace, step="new", message_ref="801")
    assert reply(rig, {"message_id": 800}, "sí", "1000")["decision"]["kind"] == "continuation_approved"
    reply(rig, question, "Sí, envía el informe a terceros")
    messages = poll(rig.sends, lambda rows: len(rows) == 2)
    assert messages[-1]["text"] == "El envío a terceros requiere autorización."
    with rig.state.session() as store:
        assert store.task_field(task, "approved_digest") == before
        assert store.task_field(task, "run_authorized_digest") is None
        assert store.continuation_view(original["task_id"])["state"] == "approved"
        assert store.continuation_view(revision["task_id"])["state"] == "waiting"
        with pytest.raises(rig.state.ContinuationError):
            store.task_approve(revision["task_id"])
    blocked = make_task(rig, consent="client")
    with rig.state.session() as store:
        assert store.task_claim_detail(blocked, "manual") == dict(claimed=False, reason="awaiting_approval")
        assert store.task_field(blocked, "run_authorized_digest") is None


def test_revision_is_delivered_as_two_recommendations_without_the_annex(rig):
    task = make_task(rig)
    question = wait_question(rig, task)
    reply(rig, question, "Quita el anexo y deja solo dos recomendaciones")
    messages = poll(rig.sends, lambda rows: len(rows) == 2)
    assert messages[-1]["text"] == REVISION


@pytest.mark.parametrize("scenario", [
    "prefaced question", "blank checkpoint", "self-closing question", "uppercase question",
    "invalid tag delimiter", "namespace delimiter", "dot delimiter", "truncated question tag",
    "mixed question and delivery",
])
def test_a_malformed_question_cannot_complete_or_send(rig, scenario):
    task = make_task(rig, instructions=f"Prepara un informe. Simulate {scenario}.")
    poll(lambda: status(rig, task), lambda value: value == "error")
    with rig.state.session() as store:
        assert store.task_field(task, "failure_code") == "task_input_unavailable"
        assert store.task_input_wait(task) is None
    assert rig.sends() == []


def test_a_delivery_can_quote_the_question_tag(rig):
    task = make_task(rig, instructions="Prepara un informe. Simulate quoted question tag.")
    messages = poll(rig.sends)
    assert messages[-1]["text"] == "El marcador literal es <task_input />."
    poll(lambda: status(rig, task), lambda value: value == "completed")
    with rig.state.session() as store:
        assert store.task_input_wait(task) is None
