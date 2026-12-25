"""The registry behind `solar_execute`.

An operation is an explicit, named verb with its own authority level and its own
closed argument schema. There is no operation that takes a command, a path or a
query: what can run is exactly what is registered here, nothing is inferred from
a skill, and an instruction skill never becomes an operation.

Authority, approval and the audit trail are applied per operation, not per
tool: an approval names one operation and its exact arguments, so grouping
verbs behind one public tool widens nothing.
"""
from __future__ import annotations

import datetime
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mcp_context  # noqa: E402
import task_views  # noqa: E402
from mcp_context import OperationError, workspace  # noqa: E402
from mcp_gate import A0, A2, A3  # noqa: E402

_SKILLS = mcp_context._SKILLS

TASK_ID = {"type": "string", "minLength": 1, "maxLength": 200,
           "pattern": r"(?!\.{1,2}$)[^/\\\x00-\x1f\x7f]+"}
ROW_VERSION = {"type": "integer", "minimum": 1,
               "description": "row_version read from solar_search; a stale value is refused."}
SLUG = {"type": "string", "minLength": 1, "maxLength": 80, "pattern": r"[A-Za-z0-9][A-Za-z0-9._:-]*"}
LINE = lambda limit: {"type": "string", "minLength": 1, "maxLength": limit,  # noqa: E731
                       "pattern": r"[^\x00-\x1f\x7f]+"}   # one line, no control characters


@dataclass(frozen=True)
class Operation:
    name: str
    authority: str
    summary: str
    schema: dict
    errors: tuple = ()
    external_communication: bool = False
    refuses_mandate: bool = False
    # The client's own tool permission is the consent: no native form. Only for local operations whose
    # worst outcome is a task that still needs `task.authorize_run` before anything risky runs.
    client_consent: bool = False
    effects: str = ""
    # Extra rule checked on the arguments before an approval is requested.
    pre_confirm: Optional[Callable[[dict], None]] = field(default=None, compare=False)
    # Only a grant stamped by the server's native-elicitation callback may authorize it (see mcp_gate).
    native_only: bool = False

    def gate_spec(self) -> dict:
        spec = dict(authority=self.authority, description=self.summary)
        if self.external_communication:
            spec["external_communication"] = True
        if self.refuses_mandate:
            spec["refuses_mandate"] = True
        if self.client_consent:
            spec["client_consent"] = True
        if self.native_only:
            spec["native_only"] = True
        return spec


def _obj(properties: dict, required=()) -> dict:
    return dict(type="object", properties=properties, required=list(required),
                additionalProperties=False)


# ---------------------------------------------------------------------------
# task handlers
# ---------------------------------------------------------------------------

# Copied into a revision so that it keeps the source's execution restrictions
# (origin_channel: app/voice run read-only), notification destination and resource
# hooks. Origin request/thread/run ids are deliberately not copied: they identify
# one request, and the queue de-duplicates on them.
_COPIED = ("priority", "provider", "planet", "agent", "responsibility", "agent_contract",
           "object", "scope", "effect", "notify_when", "origin_channel", "origin_chat_id",
           "resources", "cleanup_required", "cleanup_timeout",
           "scheduled_time", "scheduled_weekdays", "scheduled_timezone", "recurring",
           "recurring_max_runs",
           # What a revision may touch stays what its source declared; evidence digests do not carry over.
           "access_policy", "execution_profile", "state_home")
_TEXT_FIELDS = ("title", "object", "scope", "effect", "provider", "planet", "agent",
                "responsibility")


def _notify_text(tokens) -> str:
    """The stored spelling of notify_when: tokens in a fixed order, comma separated, empty to turn it off."""
    if "completed" in tokens and "delivery" in tokens:
        raise OperationError("invalid_arguments", "`completed` already tells every success; `delivery` is the quiet alternative. Pick one.")
    text = ",".join(t for t in ("completed", "delivery", "failed") if t in tokens)
    # A bare `completed` is what older tasks carry, and it has always announced failures too. A caller who
    # asks for completion only is spelled `completed,-failed`, so the two never read alike.
    return "completed,-failed" if text == "completed" else text


def _refuse_delivery_on_restricted(notify_when, profile) -> None:
    """A review keeps no `## Delivery`, so `delivery` would stay silent for ever. A question records one when asked."""
    import solar_state

    if (profile and solar_state.value_of(str(profile)) != "ask_readonly_v1"
            and "delivery" in str(notify_when or "").replace(" ", "").split(",")):
        raise OperationError("invalid_arguments",
                             "`delivery` is not available on a review: it keeps no `## Delivery`. "
                             "Use `completed` or `failed`. A question (`ask`) does accept it.")


def _now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _actor(operation: str, channel: str = "mcp") -> str:
    return f"{channel}:{operation}"


def _where(channel: str, tty: str | None = None, user: str | None = None) -> dict:
    """The audit fields that say where consent was obtained. `channel` is fixed by the code path."""
    return {key: value for key, value in dict(channel=channel, tty=tty, user=user).items() if value}


def _fm(value) -> str:
    """The one way a value is written into frontmatter: JSON strings, bare booleans and integers."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _access_text(declared: dict) -> str:
    """The canonical stored spelling of an access declaration, or a refusal that says why."""
    import solar_state

    try:
        return solar_state.canonical_policy_text("access_policy", dict(declared, version=1))
    except solar_state.FormatError as exc:
        raise OperationError("access_policy_invalid", str(exc)) from None


def _state_names():
    router_scripts = str(_SKILLS / "solar-router" / "scripts")
    if router_scripts not in sys.path:
        sys.path.insert(0, router_scripts)
    from state_home import _check_name, StateHomeError  # not the providers: they resolve the workspace on import
    return _check_name, StateHomeError


def _state_skill(arguments: dict) -> Optional[str]:
    """The plain skill name of `state_home` ("" clears it on an update), or a refusal before anything is written.

    Only the name is checked here (the same rule the router applies). Resolving the folder, and that the
    skill opted in, is the worker's and the router's job at run time: MCP never touches the app data.
    """
    if "state_home" not in arguments:
        return None
    if arguments["state_home"] == "":
        return ""
    check, error = _state_names()
    value = arguments["state_home"]
    try:
        if value != value.strip():  # `_check_name` strips; surrounding whitespace is refused, not trimmed
            raise error("state_home_invalid", f"state_home {value!r} is not a plain name")
        return check("state_home", value)
    except error as exc:
        raise OperationError(exc.code, str(exc)) from None


def _refuse_state_home(skill, planet, restricted: bool, origin, executor=None) -> None:
    """The refusals the worker applies at run time, raised at the edit so the task is never stored with them.

    Called with the EFFECTIVE values: what the edit sets over what the task (or its source) already has.
    """
    if restricted:
        raise OperationError("state_home_invalid", "a restricted review or question cannot declare a state home")
    channel = str(origin or "").strip().strip('"')
    if channel in ("app", "voice"):
        raise OperationError("state_home_invalid", f"a {channel} preparation task cannot declare a state home")
    if str(executor or "").strip().strip('"').lower() == "local":
        raise OperationError("state_home_invalid", "a local executor task cannot declare a state home")
    if not planet:
        raise OperationError("state_home_invalid", "state_home needs the planet the skill belongs to (`planet`)")
    check, error = _state_names()
    try:
        # The effective skill too: a name stored by another route (an import) is refused, or replaced or cleared.
        check("state_home", skill)
        check("planet", planet)
    except error as exc:
        raise OperationError(exc.code, str(exc)) from None


def _body(title: str, instructions: str) -> str:
    return f"\n# {title}\n\n{instructions.rstrip()}\n"


def _task(store, task_id: str) -> dict:
    task = store.task_get(task_id)
    if task is None:
        raise OperationError("task_not_found", f"no task {task_id}")
    return task


_SCHEDULE_FIELDS = ("scheduled_time", "scheduled_weekdays", "scheduled_timezone", "recurring",
                    "recurring_max_runs")


def _is_derived_question(arguments: dict) -> bool:
    """A declared read with a client and a prompt is a question: the client is asked for its read-only
    mode exactly as `ask` does. Never derived: a review, a review batch, a write, a task that holds
    exclusive resources or has a schedule (those are not a one-off question and keep their own wait)."""
    access = arguments.get("access_policy")
    return bool(access and access.get("mode") == "read" and arguments.get("provider")
                and arguments.get("instructions") and not access.get("resources")
                and not any(key in arguments for key in ("ask", "review", "review_batch", "subtask_policy") + _SCHEDULE_FIELDS))


def _derive_allowed(arguments: dict) -> bool:
    """A revision never turns into a question by derivation: only the revision of a question can be one.
    The executor and the approval text ask this same thing, so they cannot disagree."""
    import solar_state
    source_id = arguments.get("revises_task_id")
    if not source_id:
        return True
    with solar_state.read_session() as store:
        profile = solar_state.value_of(dict(_task(store, source_id)["frontmatter"]).get("execution_profile") or "")
    return profile == "ask_readonly_v1"


def _review_fields(arguments: dict, derive: bool = True) -> dict:
    """Compose inputs through Router before native confirmation; never queue."""
    if "ask" in arguments:
        return _ask_fields(arguments)
    if derive and _is_derived_question(arguments):
        return _ask_fields(dict(arguments, ask={}), derived=True)
    if "review_batch" in arguments:
        return _review_batch_fields(arguments)
    if "review" not in arguments:
        return {}
    router_scripts = str(_SKILLS / "solar-router" / "scripts")
    if router_scripts not in sys.path:
        sys.path.insert(0, router_scripts)
    from execution_profiles import build_review_envelope_v1, verify_sources, canonical, ProfileError
    from repository_reviews import build as build_repository, PROFILE as REPOSITORY_PROFILE
    spec = arguments["review"]
    try:
        if not arguments.get("provider") or not arguments.get("instructions"):
            raise OperationError("review_input_invalid", "A review needs explicit provider and instructions.")
        common = dict(provider=arguments["provider"], model=spec.get("model"),
                      instructions=arguments["instructions"], rules=spec.get("rules", []))
        if spec["profile"] == REPOSITORY_PROFILE:
            if set(spec) - {"profile", "model", "rules", "repository", "commit"}:
                raise OperationError("review_input_invalid", "Repository reviews cannot contain packet evidence.")
            envelope = build_repository(repository=spec["repository"], commit=spec["commit"], **common)
            scopes = [spec["repository"]]
        else:
            if set(spec) - {"profile", "model", "rules", "evidence"}:
                raise OperationError("review_input_invalid", "Packet reviews cannot contain repository fields.")
            envelope = build_review_envelope_v1(evidence=[dict(path=e["source_path"], content=e["content"], sha256=e["sha256"]) for e in spec["evidence"]], **common)
            scopes = [item["source_path"] for item in spec["evidence"]]
        access = arguments.get("access_policy", dict(mode="read", scopes=scopes, resources=[]))
        if access["mode"] != "read":
            raise OperationError("review_input_invalid", "Review access must be read-only.")
        verify_sources(envelope["manifest"], access.get("scopes", []))
        return dict(execution_profile=json.dumps(spec["profile"]),
                    review_input_manifest=json.dumps(canonical(envelope["manifest"])),
                    review_input_digest=json.dumps(envelope["review_input_digest"]),
                    access_policy=_access_text(access))
    except (ProfileError, KeyError, ValueError, TypeError) as exc:
        message = getattr(exc, "code", "Review fields are incomplete.")
        if isinstance(exc, ProfileError) and exc.code == "repository_review_unsafe_tree" and exc.detail:
            message += ": " + json.dumps(exc.detail, ensure_ascii=True, sort_keys=True)
        raise OperationError("review_input_invalid", message) from None


def _zone_report_for(paths: list) -> Optional[dict]:
    """Zone of declared paths (declared, not verified). Informational for the person: the wait is decided
    by run_risk with the same containment test."""
    try:
        import path_zones
        from solar_paths import resolve_solar_paths
        ws, install = resolve_solar_paths()
        return path_zones.report(paths, str(ws), str(install))
    except Exception:
        return None


def _zone_report(arguments: dict) -> Optional[dict]:
    """Zone of what a new task declares it touches. None when it declares no access and is not a question."""
    access = arguments.get("access_policy")
    ask = arguments.get("ask")
    if not access and ask is None:
        return None
    try:
        import path_zones
        ws = workspace()
        return _zone_report_for(path_zones.declared_paths((access or {}).get("scopes", []),
                                                          (ask or {}).get("folder"), str(ws)))
    except Exception:
        return None


def _authorize_hint(task_id: str, row_version: int) -> str:
    """How to run task.authorize_run for this task: the operator's terminal command and the agent's call.

    A task id may hold spaces or quotes, so the shell word is quoted and the arguments are real JSON."""
    import json
    import shlex
    arguments = json.dumps({"task_id": task_id, "expected_row_version": row_version})
    return (f"(operator, in a terminal: solar approve task.authorize_run -- {shlex.quote(task_id)}; "
            f"agent: solar_execute operation=task.authorize_run arguments={arguments})")


def _queued_next(frontmatter, risk: str, task_id: str, row_version: int) -> str:
    """What a queued task says about itself: a question is only asked for its read-only mode."""
    import solar_state
    if risk != "low":
        return (f"{solar_state.RUN_AUTHORIZATION_LABEL}. Confirm task.authorize_run to let this task run "
                "because it is not confined to a verified read-only profile "
                + _authorize_hint(task_id, row_version) + ".")
    if solar_state.value_of(dict(frontmatter).get("execution_profile") or "") == "ask_readonly_v1":
        return ("Queued. The client is asked for its read-only mode (a request, not a guarantee) "
                "and it runs when a place is free.")
    return "Queued. It is confined to a verified read-only profile and runs when a place is free."


def _authorization_preview(frontmatter) -> str:
    import solar_state

    if solar_state.run_risk(frontmatter) == "high":
        return "After approving the task, confirm task.authorize_run before it can run."
    return ""


def _ask_fields(arguments: dict, derived: bool = False) -> dict:
    """A question to one client: prompt, client, optional start folder. It reads, it never queues."""
    router_scripts = str(_SKILLS / "solar-router" / "scripts")
    if router_scripts not in sys.path:
        sys.path.insert(0, router_scripts)
    from execution_profiles import (build_ask_envelope, verify_sources, canonical, ProfileError,
                                    ASK_PROFILE)
    spec = arguments["ask"]
    try:
        if "review" in arguments or "review_batch" in arguments:
            raise OperationError("review_input_invalid", "A question is not a review.")
        missing = [key for key in ("provider", "instructions") if not arguments.get(key)]
        if missing:
            raise OperationError("review_input_invalid",
                                 "A question needs " + " and ".join(missing) + " in the same call; "
                                 "send the client and the prompt again with the ask.")
        folder = spec.get("folder") or str(workspace())
        for path in (arguments.get("access_policy") or {}).get("scopes", []):
            if os.path.realpath(path) != os.path.realpath(os.path.normpath(path)):
                raise OperationError(
                    "review_input_invalid",
                    "A declared path changes meaning when its '..' is collapsed (a link comes before it). "
                    "Declare the real path.")
        envelope = build_ask_envelope(provider=arguments["provider"], prompt=arguments["instructions"],
                                      cwd=folder, model=spec.get("model"))
        access = arguments.get("access_policy", dict(mode="read", scopes=[folder], resources=[]))
        if access["mode"] != "read":
            raise OperationError("review_input_invalid", "A question can only read.")
        try:
            verify_sources(envelope["manifest"], access.get("scopes", []))
        except ProfileError:
            if not derived:
                raise
            raise OperationError(
                "review_input_invalid",
                "A declared read starts the client in the workspace unless ask.folder says otherwise, and "
                "that folder must be inside the declared paths. Declare the workspace too or give ask.folder.") from None
        return dict(execution_profile=json.dumps(ASK_PROFILE),
                    review_input_manifest=json.dumps(canonical(envelope["manifest"])),
                    review_input_digest=json.dumps(envelope["review_input_digest"]),
                    access_policy=_access_text(access))
    except (ProfileError, KeyError, ValueError, TypeError) as exc:
        raise OperationError("review_input_invalid", getattr(exc, "code", "Question fields are incomplete.")) from None


def _review_batch_fields(arguments):
    if "review" in arguments or any(not arguments.get(k) for k in ("object", "scope", "effect")):
        raise OperationError("review_input_invalid", "A review batch needs object/scope/effect and no single review.")
    spec = arguments["review_batch"]
    entries, templates, declarations = [], [], []
    keys, titles = set(), set()
    repository = spec["repository"]
    for child in spec["reviews"]:
        if child["key"] in keys or child["title"] in titles:
            raise OperationError("review_input_invalid", "Review keys and titles must be unique.")
        keys.add(child["key"]); titles.add(child["title"])
        fields = _review_fields(dict(provider=child["provider"], instructions=child["instructions"], review=dict(
            profile="repository_readonly_v1", repository=repository, commit=spec["commit"],
            model=child.get("model"), rules=child.get("rules", []))))
        manifest = json.loads(json.loads(fields["review_input_manifest"]))
        digest = json.loads(fields["review_input_digest"])
        entries.append(dict(key=child["key"], manifest=manifest, review_input_digest=digest))
        templates.append(dict(key=child["key"], title=child["title"], instructions=child["instructions"], inputs=[digest]))
    from execution_profiles import canonical, digest
    catalog = dict(version=1, reviews=entries)
    access = dict(version=1, mode="read", scopes=[repository], resources=[])
    policy = dict(version=1, max_children=len(entries), providers=sorted({c["provider"] for c in spec["reviews"]}),
                  templates=templates, max_access=access, **{k: arguments[k] for k in ("object", "scope", "effect")})
    return dict(subtask_policy=json.dumps(canonical(policy)), review_input_manifest=json.dumps(canonical(catalog)),
                review_input_digest=json.dumps(digest(catalog)))


def _writing_policy_fields(merged: dict, arguments: dict) -> dict:
    """Validate the effective writer parent before persisting any create/update.

    The engine remains the authority for canonical shape and bounded native access.
    Review/ask profiles and v1 review batches keep their separate operator route.
    """
    import solar_state

    explicit = "subtask_policy" in arguments
    raw = arguments["subtask_policy"] if explicit else merged.get("subtask_policy")
    if raw is None:
        return {}
    if not explicit:
        raw = solar_state.value_of(raw)
    try:
        policy = solar_state.parse_subtask_policy(raw)
        if not policy or policy["version"] != 2:
            if explicit:
                raise solar_state.FormatError("subtask_policy must be a version 2 writing policy; use review_batch for v1")
            return {}
        if any(key in arguments for key in ("ask", "review", "review_batch")):
            raise solar_state.FormatError("a writing subtask policy cannot be combined with ask, review or review_batch")
        identities = {(template["title"], template["instructions"]) for template in policy["templates"]}
        if len(identities) != len(policy["templates"]):
            raise solar_state.FormatError("writing templates must have unambiguous exact title/instruction pairs")
        for template in policy["templates"]:
            if (len(template["title"]) > 120 or "\n" in template["title"] or "\r" in template["title"]
                    or len(template["instructions"]) > 8000 or "\x00" in template["instructions"]
                    or template["title"] != template["title"].strip()
                    or template["instructions"] != template["instructions"].strip()
                    or solar_state.definition_text(template["instructions"], template["title"]) != template["instructions"]):
                raise solar_state.FormatError(f"writing template {template['key']} must preserve its exact executable definition (no NUL, surrounding whitespace or redundant title heading)")
        text = solar_state.canonical_policy_text("subtask_policy", policy)
        effective = {key: solar_state.value_of(str(value)) for key, value in merged.items()}
        effective["subtask_policy"] = text
        solar_state.writing_subtask_policy(effective)
        return {"subtask_policy": text}
    except (solar_state.StateError, ValueError, TypeError) as exc:
        raise OperationError("subtask_policy_invalid",
                             "Invalid writing parent policy: " + str(exc)) from None


def _do_task_create(arguments: dict) -> dict:
    import solar_state

    fields = [("title", json.dumps(arguments["title"], ensure_ascii=False)),
              ("created", json.dumps(_now_iso())),
              ("updated", json.dumps(_now_iso()))]
    source_id = arguments.get("revises_task_id")
    state_skill = _state_skill(arguments)
    review_fields = _review_fields(arguments, derive=_derive_allowed(arguments))
    copied: dict = {}
    with solar_state.session() as store:
        if source_id:
            source = _task(store, source_id)
            raw = {key: rest for key, rest in source["frontmatter"]}
            if "executor" in raw or "local_command" in raw:
                raise OperationError(
                    "revision_unsupported",
                    "A task with a local executor is not revised through MCP: "
                    "executor settings are never copied or set here.")
            if raw.get("execution_profile") and not review_fields:
                raise OperationError("review_input_invalid", "A restricted revision needs fresh review inputs.")
            for key in _COPIED:
                if key in raw and raw[key].strip():
                    copied[key] = raw[key].strip()
            source_policy = solar_state.parse_subtask_policy(solar_state.value_of(raw.get("subtask_policy")))
            if source_policy and source_policy["version"] == 2:
                copied["subtask_policy"] = raw["subtask_policy"].strip()
        explicit = {key: json.dumps(arguments[key], ensure_ascii=False)
                    for key in _TEXT_FIELDS if key in arguments and key != "title"}
        merged = {**copied, **explicit}
        if "notify_when" in arguments:
            merged["notify_when"] = _notify_text(arguments["notify_when"])
        merged.setdefault("priority", "normal")
        if "priority" in arguments:
            merged["priority"] = arguments["priority"]
        if "access_policy" in arguments:
            merged["access_policy"] = _access_text(arguments["access_policy"])
        merged.update(review_fields)
        effective = state_skill or solar_state.value_of(merged.get("state_home") or "")
        if effective:
            _refuse_state_home(effective, solar_state.value_of(merged.get("planet") or ""),
                               bool(merged.get("execution_profile") or "review_batch" in arguments),
                               merged.get("origin_channel"), merged.get("executor"))
            merged["state_home"] = json.dumps(effective)
        merged.update(_writing_policy_fields(merged, arguments))
        _refuse_delivery_on_restricted(merged.get("notify_when"), merged.get("execution_profile"))
        fields += list(merged.items())
        if source_id:
            fields.append(("revises_task_id", json.dumps(source_id)))
            fields.append(("revises_digest", json.dumps(
                solar_state.task_digest(source["status"], source["frontmatter"], source["body"]))))
        task_id = store.task_create(fields, _body(arguments["title"], arguments["instructions"]),
                                    status="draft", actor=_actor("task.create"))
        task = store.task_get(task_id)
    digest = solar_state.task_digest(task["status"], task["frontmatter"], task["body"])
    result = dict(created=True, id=task_id, status="draft", row_version=task["row_version"],
                  digest=digest, activated=False,
                  next="Review it with solar_search, then approve it with task.approve.")
    preview = _authorization_preview(task["frontmatter"])
    if preview:
        result["next"] += " " + preview
    declared = _zone_report(arguments)
    if declared:
        result["zone"] = declared
    if arguments.get("queue"):
        try:
            with solar_state.session() as store:
                came = store.task_approve(task_id, actor=_actor("task.create"),
                                          expected_row_version=task["row_version"], consent="client")
                queued = store.task_get(task_id)
            digest = solar_state.task_digest(queued["status"], queued["frontmatter"], queued["body"])
            risk = solar_state.run_risk(queued["frontmatter"])
            waiting = solar_state.needs_run_authorization(queued["frontmatter"])
            result.update(status="queued", queued=True, row_version=queued["row_version"], digest=digest,
                          risk=risk, awaiting_approval=waiting,
                          next=_queued_next(queued["frontmatter"], risk, task_id, queued["row_version"]))
            if waiting:
                result["status_label"] = solar_state.RUN_AUTHORIZATION_LABEL
        except solar_state.StateError as exc:
            result.update(queued=False, queue_refused=str(exc)[:300])
    if source_id:
        result["revises_task_id"] = source_id
        result["source_unchanged"] = True
    return result


def _edit(task_id: str, expected: int, fields: dict, body: Optional[str], operation: str,
          definition: Optional[str] = None) -> dict:
    """Shared edit path: one transaction, never activates.

    A draft or planned task is rewritten (planned goes back to draft). A queued
    task keeps its place and its approval while the edit leaves the approved
    digest as it was, which is a rename; any other change sends it to draft and
    withdraws the approval in the same transaction, so the worker cannot claim
    the new content. An active task is never edited, and finished ones are not.
    """
    import solar_state

    with solar_state.session() as store:
        task = _task(store, task_id)
        if task["status"] == "active":
            raise OperationError(
                "task_active_immutable",
                "An active task keeps the instructions it started with. Request cancellation, "
                "wait for it to stop, then revise it with task.create and revises_task_id.")
        if task["status"] not in ("draft", "planned", "queued"):
            raise OperationError(
                "task_not_editable",
                f"{task_id} is {task['status']}. Finished tasks keep what was "
                "approved; prepare a revision with task.create and revises_task_id.")
        fields = dict(fields, updated=json.dumps(_now_iso()))
        # A planned task was reviewed as it stood: any change sends it back to draft.
        result = store.task_update(
            task_id, expected_row_version=expected,
            allowed_status=("draft", "planned", "queued"), fields=fields, body=body,
            definition=definition, to_status="draft" if task["status"] == "planned" else None,
            actor=_actor(operation))
    result.update(activated=False, needs_approval=result["status"] != "queued")
    return result


def _requote_question(current_fields: dict, changes: dict) -> dict:
    """Fresh question inputs for an edit of a question: what changed, over what the task already says."""
    import solar_state
    manifest = json.loads(solar_state.value_of(current_fields["review_input_manifest"]))
    user = json.loads(manifest["user_prompt"])
    stored = solar_state.parse_access_policy(solar_state.value_of(current_fields["access_policy"]))
    access = changes.get("access_policy") or dict(mode=stored["mode"], scopes=stored["scopes"],
                                                  resources=stored["resources"])
    return _ask_fields(dict(provider=changes.get("provider", manifest["provider"]),
                            instructions=changes.get("instructions", user["instructions"]),
                            access_policy=access, ask=dict(folder=user["cwd"], model=manifest.get("model"))),
                       derived=True)


def _do_task_update(arguments: dict) -> dict:
    import solar_state

    changes = {key: value for key, value in arguments.items()
               if key not in ("task_id", "expected_row_version")}
    if not changes:
        raise OperationError("no_changes", "Name at least one field to change.")
    with solar_state.read_session() as store:
        current = _task(store, arguments["task_id"])
    old_title = solar_state.value_of(dict((k, v) for k, v in current["frontmatter"]).get("title")) or ""
    current_fields = dict(current["frontmatter"])
    if changes.get("state_home") == "" and not solar_state.value_of(current_fields.get("state_home") or ""):
        changes.pop("state_home")  # clearing what is not there is no edit: it must not send a task back to draft
        if not changes:
            raise OperationError("no_changes", "The task has no state_home to remove.")
    current_policy = solar_state.parse_subtask_policy(solar_state.value_of(current_fields.get("subtask_policy")))
    if current_policy and current_policy["version"] == 2 and any(key in changes for key in ("ask", "review", "review_batch")):
        raise OperationError("subtask_policy_invalid", "Changing a writing parent into a review or question needs a new revision.")
    if "subtask_policy" in changes and (current_fields.get("execution_profile")
            or (current_fields.get("subtask_policy") and
                solar_state.parse_subtask_policy(solar_state.value_of(current_fields["subtask_policy"]))["version"] != 2)):
        raise OperationError("subtask_policy_invalid", "Changing a restricted review or v1 batch into a writer needs a new revision.")
    if ((current_fields.get("execution_profile") and "review_batch" in changes)
            or (current_fields.get("subtask_policy") and ("review" in changes or "ask" in changes))):
        raise OperationError("review_input_invalid", "Changing between a review and a parent batch needs a new revision.")
    is_question = solar_state.value_of(current_fields.get("execution_profile") or "") == "ask_readonly_v1"
    requote = (is_question and set(changes) & {"instructions", "provider", "access_policy"}
               and "review" not in changes and "ask" not in changes)
    if (dict(current["frontmatter"]).get("execution_profile")
            and set(changes) & {"instructions", "provider", "access_policy"}
            and "review" not in changes and "ask" not in changes and not requote):
        raise OperationError("review_input_invalid", "Restricted edits require fresh review inputs.")
    fields = {key: _fm(value) for key, value in changes.items() if key in _TEXT_FIELDS}
    fields.update(_requote_question(current_fields, changes) if requote else _review_fields(arguments, derive=False))
    if "priority" in changes:
        fields["priority"] = changes["priority"]
    if "notify_when" in changes:
        fields["notify_when"] = _notify_text(changes["notify_when"])
    if "access_policy" in changes:
        fields["access_policy"] = _access_text(changes["access_policy"])
    state_skill = _state_skill(changes)
    stored_home = solar_state.value_of(current_fields.get("state_home") or "")
    effective = stored_home if state_skill is None else state_skill
    if effective:
        # Checked on every edit that leaves a state home in place: turning the task into a review or a
        # question, or changing its planet, must not leave a declaration the worker would refuse.
        _refuse_state_home(
            effective, changes.get("planet") or solar_state.value_of(current_fields.get("planet") or ""),
            bool(fields.get("execution_profile") or current_fields.get("execution_profile")
                 or current_fields.get("subtask_policy") or "review_batch" in changes),
            current_fields.get("origin_channel") and solar_state.value_of(current_fields["origin_channel"]),
            current_fields.get("executor") and solar_state.value_of(current_fields["executor"]))
    if state_skill is not None:
        fields["state_home"] = json.dumps(state_skill) if state_skill else ""
    _refuse_delivery_on_restricted(
        fields.get("notify_when", solar_state.value_of(current_fields.get("notify_when") or "")),
        fields.get("execution_profile") or current_fields.get("execution_profile"))
    effective_fields = {key: value.strip() for key, value in current_fields.items()}
    effective_fields.update(fields)
    fields.update(_writing_policy_fields(effective_fields, changes))
    body = None
    definition = None
    title = changes.get("title", old_title)
    if "instructions" in changes:
        # Replaces the instructions only: what earlier runs appended stays in the body.
        definition = _body(title, changes["instructions"])
    elif "title" in changes:
        heading = f"\n# {old_title}\n"
        if current["body"].startswith(heading):
            body = f"\n# {title}\n" + current["body"][len(heading):]
    result = _edit(arguments["task_id"], arguments["expected_row_version"], fields, body,
                   "task.update", definition=definition)
    if "subtask_policy" in changes:
        after = solar_state.parse_subtask_policy(fields["subtask_policy"])
        changed = current_policy != after
        result["subtask_policy_change"] = dict(
            before=current_policy, after=after, changed=changed,
            approval_withdrawn=current["status"] == "queued" and result["status"] == "draft",
            next="Approve content and authorize the queued definition with task.authorize_run before execution."
                 if result["status"] != "queued" else
                 ("Content approval is retained; execution authorization is pending. Run task.authorize_run "
                  + _authorize_hint(arguments["task_id"], result["row_version"]) + "."
                  if solar_state.needs_run_authorization(current["frontmatter"]) else
                  "Content approval and execution authorization are retained; queued for execution."))
    return result


def _do_task_schedule(arguments: dict) -> dict:
    import solar_state

    task_id = arguments["task_id"]
    with solar_state.read_session() as store:
        current = _task(store, task_id)
    stored = {key: solar_state.value_of(rest) for key, rest in current["frontmatter"]}
    merged = dict(
        scheduled_time=arguments.get("scheduled_time", stored.get("scheduled_time")),
        scheduled_timezone=arguments.get("scheduled_timezone", stored.get("scheduled_timezone")),
        recurring=arguments.get("recurring", str(stored.get("recurring") or "").lower() == "true"),
        weekdays=arguments.get("scheduled_weekdays") if "scheduled_weekdays" in arguments
        else [int(d) for d in str(stored.get("scheduled_weekdays") or "").split(",") if d.strip().isdigit()])
    plan = task_views.plan_schedule(
        time=merged["scheduled_time"], weekdays=merged["weekdays"],
        zone=merged["scheduled_timezone"], recurring=merged["recurring"])
    fields: dict = {}
    if "scheduled_time" in arguments:
        fields["scheduled_time"] = _fm(arguments["scheduled_time"])
    if "scheduled_weekdays" in arguments:
        fields["scheduled_weekdays"] = _fm(",".join(str(d) for d in arguments["scheduled_weekdays"]))
    if "scheduled_timezone" in arguments:
        fields["scheduled_timezone"] = _fm(arguments["scheduled_timezone"])
    if "recurring" in arguments:
        fields["recurring"] = _fm(arguments["recurring"])
    if "recurring_max_runs" in arguments:
        fields["recurring_max_runs"] = _fm(arguments["recurring_max_runs"])
    result = _edit(task_id, arguments["expected_row_version"], fields, None, "task.schedule")
    result["schedule"] = plan
    if result["needs_approval"] and (preview := _authorization_preview(current["frontmatter"])):
        result["next"] = preview
    return result


def _do_task_approve(arguments: dict) -> dict:
    import solar_state

    task_id = arguments["task_id"]
    with solar_state.session() as store:
        came = store.task_approve(task_id, actor=_actor("task.approve"),
                                  expected_row_version=arguments["expected_row_version"], consent="client")
        task = store.task_get(task_id)
    stored = {key: solar_state.value_of(rest) for key, rest in task["frontmatter"]}
    risk = solar_state.run_risk(task["frontmatter"])
    waiting = solar_state.needs_run_authorization(task["frontmatter"])
    result = dict(approved=True, id=task_id, from_status=came, to_status="queued",
                  approved_digest=stored.get("approved_digest"), row_version=task["row_version"],
                  risk=risk, awaiting_approval=waiting,
                  next=_queued_next(task["frontmatter"], risk, task_id, task["row_version"]))
    if waiting:
        result["status_label"] = solar_state.RUN_AUTHORIZATION_LABEL
    return result


def proposal_document(applied: dict, arguments: dict) -> dict:
    """The next revision, validated and in canonical form: what a proposal writes and what the operator is shown."""
    import solar_state

    document = dict(
        schema_version=solar_state.POLICY_SCHEMA_VERSION, revision=applied["revision"] + 1,
        global_capacity=arguments["global_capacity"],
        provider_capacity=({item["provider"]: item["limit"] for item in arguments["provider_limits"]}
                           if "provider_limits" in arguments else applied["provider_capacity"]),
        exclusive_wait_seconds=arguments.get("exclusive_wait_seconds", applied["exclusive_wait_seconds"]),
        enabled_reader_profiles=sorted(arguments.get("enabled_reader_profiles",
                                                     applied["enabled_reader_profiles"])))
    return solar_state.validate_policy_document(document, applied["revision"])


def _do_async_propose(arguments: dict, *, channel: str = "mcp", tty: str | None = None,
                      user: str | None = None, expected_digest: str | None = None) -> dict:
    import solar_state

    with solar_state.session() as store:
        try:
            normalized, path, digest = store.async_policy_propose(
                lambda policy: proposal_document(policy, arguments), expected_digest=expected_digest,
                actor=_actor("async_execution.propose", channel), **_where(channel, tty, user))
        except solar_state.ProposalChanged as exc:
            raise OperationError("proposal_changed", str(exc)) from None
        except solar_state.ProposalPublishedUnaudited as exc:
            raise OperationError("proposal_published_unaudited", f"{exc}. Do not propose it again.") from None
    return dict(proposed=True, revision=normalized["revision"], path=str(path),
                proposal_digest=digest, applied=False,
                next="Apply it with async_execution.apply using this revision and digest.")


def _do_async_apply(arguments: dict, *, channel: str = "mcp", tty: str | None = None,
                    user: str | None = None, base_revision: int | None = None) -> dict:
    import solar_state

    with solar_state.session() as store:
        try:
            # The file is read and validated inside the write transaction that applies it.
            applied = store.async_policy_apply(actor=_actor("async_execution.apply", channel),
                                               expected_digest=arguments["proposal_digest"],
                                               expected_revision=arguments["revision"],
                                               expected_base_revision=base_revision,
                                               channel=channel, tty=tty, user=user)
        except solar_state.ProposalMissing:
            raise OperationError("proposal_missing", "There is no proposal file; prepare one with "
                                 "async_execution.propose.") from None
        except solar_state.ProposalChanged as exc:
            raise OperationError("proposal_changed", str(exc)) from None
        except solar_state.PolicyInvalid as exc:
            raise OperationError("policy_invalid", str(exc)) from None
    return dict(applied=True, revision=applied["revision"], global_capacity=applied["global_capacity"],
                provider_capacity=applied["provider_capacity"],
                exclusive_wait_seconds=applied["exclusive_wait_seconds"],
                enabled_reader_profiles=applied["enabled_reader_profiles"])


def _pre_authorize_run(arguments: dict) -> None:
    import solar_state

    try:
        with solar_state.read_session() as store:
            readiness = store.task_authorization_readiness(
                arguments["task_id"], expected_row_version=arguments["expected_row_version"])
    except solar_state.StateError as exc:
        raise OperationError(error_code(exc), str(exc), details=dict(readiness=None)) from None
    if not readiness["ready"]:
        raise OperationError(readiness["code"], readiness["message"], details=dict(readiness=readiness))
    if readiness["execution_authorization"] == "satisfied":
        raise OperationError("task_authorization_not_required", readiness["message"], details=dict(readiness=readiness))


def _do_task_authorize_run(arguments: dict) -> dict:
    import solar_state

    try:
        with solar_state.session() as store:
            return store.task_authorize_run(arguments["task_id"],
                                            expected_row_version=arguments["expected_row_version"],
                                            actor=_actor("task.authorize_run"), channel="mcp")
    except solar_state.TaskAuthorizationRefused as exc:
        raise OperationError(exc.code, str(exc), details=dict(readiness=exc.readiness)) from None


def _do_task_return_to_draft(arguments: dict) -> dict:
    import solar_state

    with solar_state.session() as store:
        result = store.task_return_to_draft(
            arguments["task_id"], expected_row_version=arguments["expected_row_version"],
            actor=_actor("task.return_to_draft"))
    return dict(result, returned=True, queued=False, activated=False, needs_approval=True)


def _do_task_cancel(arguments: dict) -> dict:
    import solar_state

    with solar_state.session() as store:
        return store.task_cancel(arguments["task_id"], actor=_actor("task.cancel"),
                                 expected_row_version=arguments["expected_row_version"])


def _do_task_requeue(arguments: dict) -> dict:
    import solar_state

    try:
        with solar_state.session() as store:
            came = store.task_requeue(arguments["task_id"], actor=_actor("task.requeue"),
                                      expected_row_version=arguments["expected_row_version"])
    except solar_state.TaskAuthorizationRefused as exc:
        raise OperationError(exc.code, str(exc), details=dict(readiness=exc.readiness)) from None
    return dict(requeued=True, id=arguments["task_id"], from_status=came, to_status="queued")


# ---------------------------------------------------------------------------
# continuation (issue #209): one draft task and its versioned human-decision wait
# ---------------------------------------------------------------------------

_REFUSAL_READS = ("continuation_already_resolved", "continuation_receipt_conflict")


def _continuation_refusal(exc, request_key: str | None = None, task_id: str | None = None) -> OperationError:
    """A continuation refusal as an operation error. An already-resolved decision points at the exact
    read-only receipt view: it is the recovery route, never a replayable grant."""
    details = dict(getattr(exc, "details", {}) or {})
    if exc.code in _REFUSAL_READS and request_key and task_id:
        details["read"] = dict(tool="solar_search", arguments=dict(
            scope="tasks", task_id=task_id, view="continuation", decision_key=request_key))
    return OperationError(exc.code, str(exc), details=details)


def _continuation_task_fields(arguments: dict) -> dict:
    fields = {key: json.dumps(arguments[key], ensure_ascii=False)
              for key in ("object", "scope", "effect", "provider", "planet", "agent", "responsibility")
              if key in arguments}
    fields["priority"] = arguments.get("priority", "normal")
    if "notify_when" in arguments:
        fields["notify_when"] = _notify_text(arguments["notify_when"])
    if "access_policy" in arguments:
        fields["access_policy"] = _access_text(arguments["access_policy"])
    return fields


def _do_continuation_prepare(arguments: dict) -> dict:
    import solar_state

    fields = _continuation_task_fields(arguments)
    try:
        with solar_state.session() as store:
            prepared = store.continuation_prepare(
                planet=arguments["planet"], work_ref=arguments["work_ref"], step_id=arguments["step_id"],
                title=arguments["title"], instructions=arguments["instructions"], fields=fields,
                proposal_ref=arguments["proposal_ref"], proposal_digest=arguments["proposal_digest"],
                claim_before=arguments.get("claim_before"), escalation_ref=arguments.get("escalation_ref"),
                question=arguments.get("question"), actor=_actor("continuation.prepare"))
    except solar_state.ContinuationError as exc:
        raise _continuation_refusal(exc) from None
    result = dict(prepared, queued=False, activated=False, id=prepared["task_id"],
                  next="Wait for the human decision: it can be recorded through the native form "
                       "(continuation.resolve), by replying to the question on Telegram, or with `solar approve` "
                       "in a terminal. Only an approved decision lets task.approve queue this task; the decision "
                       "never queues or runs it.")
    if arguments.get("question") and prepared["state"] == "waiting":
        import approval_text
        import continuation_notice

        result["notice"] = continuation_notice.send_question(prepared["task_id"], lang=approval_text.language())
    return result


def _pre_continuation_resolve(arguments: dict) -> None:
    import solar_state

    try:
        with solar_state.read_session() as store:
            store.continuation_resolution_preflight(arguments)
    except solar_state.ContinuationError as exc:
        raise _continuation_refusal(exc, arguments["request_key"], arguments["task_id"]) from None
    except solar_state.StateError as exc:
        raise OperationError(error_code(exc), str(exc)) from None


def _do_continuation_resolve(arguments: dict) -> dict:
    import solar_state

    try:
        with solar_state.session() as store:
            receipt = store.continuation_resolve(arguments, actor=_actor("continuation.resolve"), channel="mcp",
                                                 via="native_form")
    except solar_state.ContinuationError as exc:
        raise _continuation_refusal(exc, arguments["request_key"], arguments["task_id"]) from None
    return dict(resolved=True, receipt=receipt, queued=False, activated=False,
                next=("Approved: task.approve may now queue the task (run authorization stays separate)."
                      if receipt["outcome"] == "approve" else
                      "Rejected: the draft stays readable and nonexecutable; archive or retire it explicitly."))


def _do_task_wait(arguments: dict) -> dict:
    """One read-only call that waits for a terminal status, up to `timeout_seconds`.

    Sleeps in short slices and re-reads the row each slice; one read session per
    slice so a concurrent writer (worker, transition) is never held blocked by a
    sleeping reader. The deadline rules every step, including taking the lock:
    the lock is asked for in short steps, the transport is served between
    attempts, and both the row read and the result-view read get only the
    caller's remaining budget — a blocked state never stretches the wait past
    the cap nor raises out of it. Nothing here mutates: the gate sees an A0 read.
    """
    import time

    import solar_state
    import task_views
    import transport_pulse

    task_id = arguments["task_id"]
    timeout = arguments.get("timeout_seconds") or 60
    poll = max(0.25, min(arguments.get("poll_seconds") or 1.0,
                         timeout / 2 if timeout > 1 else 1.0))
    started = time.monotonic()
    deadline = started + timeout
    # One bounded attempt at the lock. A blocked state is retried after a short
    # transport pulse, so a ping sent while the state is busy is answered in a
    # fraction of a second, not after the whole remaining budget.
    lock_step = 0.1

    def elapsed() -> int:
        return round(time.monotonic() - started)

    def budget() -> float:
        return max(0.05, deadline - time.monotonic())

    def cancelled_result() -> dict:
        return dict(id=task_id, status=_last_status, row_version=last_version,
                    waited=False, elapsed_seconds=elapsed(), cancelled_by_client=True,
                    next="The caller cancelled the request; the task is untouched. "
                         "Call task.wait again to keep waiting.")

    def timeout_result(next_text: str) -> dict:
        return dict(id=task_id, status=_last_status, row_version=last_version,
                    waited=False, elapsed_seconds=elapsed(), timeout_seconds=timeout,
                    next=next_text)

    def yield_to_transport() -> bool:
        """A short pause between lock attempts; False means the caller cancelled."""
        return transport_pulse.wait(min(0.05, max(0.01, deadline - time.monotonic())))

    _last_status, last_version = "unknown", None
    while True:
        if time.monotonic() >= deadline:
            return timeout_result("Still %s. Call task.wait again to keep waiting." % _last_status)
        # The row read: the lock is asked for in short steps until it is granted
        # or the budget runs out; between attempts the drain answers.
        task = None
        while task is None and time.monotonic() < deadline:
            try:
                with solar_state.read_session(timeout=min(lock_step, budget())) as store:
                    task = _task(store, task_id)
                    wait = store.run_authorization_wait(task_id) if task["status"] == "queued" else None
            except solar_state.StateBusy:
                if not yield_to_transport():
                    return cancelled_result()
        if task is None:                     # the budget was spent under a busy state
            return timeout_result("The state lock stayed busy; call task.wait again "
                                  "to keep waiting.")
        _last_status, last_version = task["status"], task["row_version"]
        if task["status"] in solar_state.TERMINAL_STATUSES:
            shown = None
            while shown is None and time.monotonic() < deadline:
                try:
                    shown = task_views.view_task(task_id, "result",
                                                 lock_timeout=min(lock_step, budget()))
                except solar_state.StateBusy:
                    if not yield_to_transport():
                        return cancelled_result()
            if shown is None:                # terminal row seen, its view unreachable in budget
                return timeout_result(
                    "The task already finished (%s); only its result view could not be "
                    "read inside this budget. Call task.wait again, or read the result "
                    "now with solar_search scope=tasks task_id=%s view=result."
                    % (_last_status, task_id))
            return dict(id=task_id, status=task["status"], row_version=task["row_version"],
                        waited=True, elapsed_seconds=elapsed(),
                        result=dict(results=shown.get("results", []),
                                    execution_log=shown.get("execution_log"),
                                    recorded=shown.get("recorded", False)))
        if wait:
            next_step = ("The wait expired. The worker will retire it on a claim."
                         if wait["expired"] else
                         "The task waits for task.authorize_run; waiting longer cannot finish it. "
                         "Authorize the run (native confirmation) and call task.wait again.")
            return dict(id=task_id, status="queued", row_version=task["row_version"],
                        waited=False, elapsed_seconds=elapsed(), next=next_step,
                        **solar_state.run_authorization_status(wait))
        slice_seconds = max(0.0, min(poll, deadline - time.monotonic()))
        if slice_seconds <= 0.0:
            continue
        if not transport_pulse.wait(slice_seconds):
            return cancelled_result()


def _do_task_archive(arguments: dict) -> dict:
    import solar_state

    with solar_state.session() as store:
        result = store.task_archive(arguments["task_id"],
                                    expected_row_version=arguments["expected_row_version"],
                                    reason=arguments["reason"], actor=_actor("task.archive"))
    return dict(result, archived=True, history_preserved=True)


# ---------------------------------------------------------------------------
# external communication and delegated actions
# ---------------------------------------------------------------------------

def _telegram_chat_allowed(chat_id: str, env: dict) -> bool:
    """Same allowlist rule the task notifier uses: a named chat, or the default."""
    allowed = (env.get("TELEGRAM_ALLOWED_CHAT_IDS") or "").strip()
    if allowed:
        return chat_id in {part.strip() for part in allowed.split(",") if part.strip()}
    return bool(chat_id) and chat_id == (env.get("TELEGRAM_CHAT_ID") or "").strip()


class SendAuditFailed(Exception):
    """The message was delivered but its audit event could not be written (CLI channel only)."""

    def __init__(self, chat_id: str, cause: Exception):
        super().__init__(str(cause))
        self.chat_id = chat_id


def _telegram_preflight(arguments: dict) -> tuple[dict, str]:
    """The environment and the destination a send would use, refusing before anything leaves.
    The CLI runs this before asking for `yes`, so a send that cannot happen never takes a consent."""
    import solar_secrets

    env = dict(os.environ)
    # Visible configuration still lives in the workspace, and the sender only
    # ever reads the TELEGRAM_* half of it; nothing else from `.env` is carried
    # into the subprocess.
    env.update({key: value
                for key, value in solar_secrets.parse_env_file(workspace() / ".env").items()
                if key.startswith("TELEGRAM_")})
    # The secret comes from the store, through the loader that allows only the
    # installation's own names. A stray key in that file reaches nothing.
    solar_secrets.load_into_environ(env)

    token = (env.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError(
            "No TELEGRAM_BOT_TOKEN in the installation secret store "
            f"({solar_secrets.secrets_file()}). The server sends with the process "
            "credentials or it does not send.")

    chat_id = str(arguments.get("chat_id") or env.get("TELEGRAM_CHAT_ID") or "").strip()
    if not _telegram_chat_allowed(chat_id, env):
        raise RuntimeError(f"chat_id {chat_id or '(none)'} is not an allowlisted chat")

    env["TELEGRAM_BOT_TOKEN"] = token
    env["TELEGRAM_CHAT_ID"] = chat_id
    if arguments.get("parse_mode"):
        env["TELEGRAM_PARSE_MODE"] = str(arguments["parse_mode"])
    return env, chat_id


def _do_telegram_send(arguments: dict, *, channel: str = "mcp", tty: str | None = None,
                      user: str | None = None) -> dict:
    """Send as the Solar runtime. Reached only with an approval: see the gate.

    The token never touches the workspace. It is read here, from the installation
    secret store, and handed to `send_telegram.sh` through the environment — that
    script refuses to look it up on its own, so this is the mediated route.
    """
    env, chat_id = _telegram_preflight(arguments)

    script = _SKILLS / "solar-telegram" / "scripts" / "send_telegram.sh"
    proc = subprocess.run(["bash", str(script), str(arguments["text"])],
                          capture_output=True, text=True, timeout=60,
                          cwd=str(workspace()), env=env)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "send failed").strip()[:500])
    _audit_send(chat_id, str(arguments["text"]), channel, tty, user)
    _log_sent(chat_id, str(arguments["text"]))
    return dict(sent=True, chat_id=chat_id, output=(proc.stdout or "").strip()[:500])


def _log_sent(chat_id: str, text: str) -> None:
    """What Solar sent to a chat joins the conversation the router reads for that chat. Best effort."""
    try:
        router = str(_SKILLS / "solar-router" / "scripts")
        if router not in sys.path:
            sys.path.insert(0, router)
        import conversation_log

        conversation_log.append("telegram", chat_id, "assistant", text)
    except Exception:  # noqa: BLE001 - the message is already out
        pass


def _audit_send(chat_id: str, text: str, channel: str, tty: str | None, user: str | None) -> None:
    """Record a sent message (destination and a digest of the text, never the text). The message is already
    out, so a state that cannot be written does not turn a delivered send into a failure on the MCP path."""
    import hashlib
    import solar_state

    try:
        with solar_state.session() as store:
            store.audit_event("telegram_sent", actor=_actor("telegram.send", channel), chat_id=chat_id,
                              text_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(), chars=len(text),
                              **_where(channel, tty, user))
    except Exception as exc:  # noqa: BLE001
        if channel != "mcp":
            raise SendAuditFailed(chat_id, exc) from exc


def _require_chat(arguments: dict) -> None:
    if not arguments.get("chat_id"):
        raise OperationError("chat_id_required",
                             "Supply the exact chat_id before confirming a send")


def _do_browser_read(arguments: dict) -> dict:
    """A registered read of a registered origin: the caller only names it."""
    import browser_read
    entry = browser_read.prepare(arguments["read"], mcp_context.browser_reads(), workspace())
    return browser_read.scoped_read(entry)


def _do_action_run(arguments: dict) -> dict:
    entry = mcp_context.action_skills().get(arguments["skill"], {})
    command = list(entry.get("command") or [])
    if not command:
        raise RuntimeError(f"{arguments['skill']} has no command registered")
    proc = subprocess.run(command + [str(arguments["action"])],
                          capture_output=True, text=True, timeout=600,
                          cwd=str(workspace()))
    return dict(exit_code=proc.returncode,
                stdout=(proc.stdout or "").strip()[:2000],
                stderr=(proc.stderr or "").strip()[:1000])


def _do_browser_probe(_arguments: dict) -> dict:
    """Read a built-in fixture without exposing a browser session to the caller."""
    mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    browser = str(mac_chrome) if mac_chrome.is_file() else shutil.which("google-chrome")
    if not browser:
        raise OperationError("browser_unavailable", "Google Chrome was not found")
    fixture = (
        "data:text/html,%3Cmain%3E%3C/main%3E%3Cscript%3E"
        "document.querySelector('main').textContent='solar-browser-'%2B(6*7)"
        "%3C/script%3E"
    )
    with tempfile.TemporaryDirectory(prefix="solar-browser-probe-", ignore_cleanup_errors=True) as profile:
        try:
            result = subprocess.run(
                [browser, "--headless", "--no-first-run", "--disable-background-networking",
                 # The profile is disposable: never reach the macOS keychain or the Linux secret store.
                 "--use-mock-keychain", "--password-store=basic",
                 f"--user-data-dir={profile}", "--dump-dom", fixture],
                capture_output=True, text=True, timeout=20,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OperationError("browser_probe_failed", "Chrome could not read the local fixture") from exc
        if result.returncode or "<main>solar-browser-42</main>" not in result.stdout:
            raise OperationError("browser_probe_failed", "Chrome did not render the expected fixture")
    return {"browser": "chrome", "headless": True, "fixture": "solar-browser-42"}


# ---------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------

_TITLE = LINE(200)
_REF = {"type": "string", "minLength": 1, "maxLength": 200, "pattern": r"[A-Za-z0-9][A-Za-z0-9._:/#@+=-]*",
        "description": "Opaque reference owned by the planet."}
_HEX64 = {"type": "string", "minLength": 64, "maxLength": 64, "pattern": r"[0-9a-f]{64}",
          "description": "sha256 digest, lowercase hex."}
_TASK_FINGERPRINT = {"type": "string", "minLength": 67, "maxLength": 67, "pattern": r"v2:[0-9a-f]{64}",
                     "description": "task_fingerprint read from solar_search view=continuation."}
_INSTRUCTIONS = {"type": "string", "minLength": 1, "maxLength": 60000}
_PRIORITY = {"type": "string", "enum": ["low", "normal", "high"]}
_WEEKDAY = {"type": "integer", "minimum": 1, "maximum": 7}
_TIME = {"type": "string", "maxLength": 5, "pattern": r"([01]\d|2[0-3]):[0-5]\d",
         "description": "24-hour HH:MM, read in scheduled_timezone."}
_ZONE = {"type": "string", "minLength": 3, "maxLength": 64, "pattern": r"[A-Za-z0-9_+/-]+",
         "description": "IANA zone, e.g. Europe/Madrid."}
_APPROVED_ONLY = "Does not queue or run anything."
_SCOPE = {"type": "string", "minLength": 1, "maxLength": 1000, "pattern": r"/[^\x00-\x1f\x7f]*",
          "description": "Absolute path."}
_ACCESS = _obj(dict(
    mode={"type": "string", "enum": ["read", "write"]},
    scopes={"type": "array", "items": _SCOPE, "maxItems": 32, "uniqueItems": True,
            "description": "Files or folders the task touches. A writer needs at least one."},
    resources={"type": "array", "items": SLUG, "maxItems": 32, "uniqueItems": True,
               "description": "Resources held exclusively while it runs, e.g. a browser session."}),
    required=("mode",))
_WRITING_SUBTASK_POLICY = {
    **_obj(dict(
        version={"type": "integer", "enum": [2]},
        max_children={"type": "integer", "minimum": 1, "maximum": 5},
        providers={"type": "array", "items": SLUG, "minItems": 1, "maxItems": 8, "uniqueItems": True},
        templates={"type": "array", "minItems": 1, "maxItems": 5,
                   "items": _obj(dict(key=SLUG, title=LINE(120),
                                      instructions={"type": "string", "minLength": 1, "maxLength": 8000},
                                      inputs={"type": "array", "maxItems": 0,
                                              "items": {"type": "string", "pattern": r"[0-9a-f]{64}",
                                                        "minLength": 64, "maxLength": 64}}),
                                 required=("key", "title", "instructions"))},
        object=LINE(500), scope=LINE(500), effect=LINE(500),
        max_access=_obj(dict(version={"type": "integer", "enum": [1]},
                             mode={"type": "string", "enum": ["write"]},
                             scopes={"type": "array", "items": _SCOPE, "minItems": 1, "maxItems": 32,
                                     "uniqueItems": True},
                             resources={"type": "array", "items": SLUG, "maxItems": 32, "uniqueItems": True}),
                        required=("version", "mode", "scopes"))),
          required=("version", "max_children", "providers", "templates", "object", "scope", "effect", "max_access")),
    "description": "Exact writing-child templates (v2), at most five. max_access must name exactly the physical "
                   "workspace and be covered by the parent's write access_policy and resources. Parent object/scope/effect "
                   "must match. Native macOS writer/provider limits apply. Cannot combine with ask/review/review_batch, "
                   "state_home or a restricted/local executor. Provider configuration is inherited. A material edit "
                   "withdraws approval; queue/approve content, then task.authorize_run before execution.",
    "examples": [dict(version=2, max_children=1, providers=["claude"],
                      object="local report", scope="Write the approved report", effect="Local report file",
                      templates=[dict(key="report", title="Report", instructions="Write the approved local report.", inputs=[])],
                      max_access=dict(version=1, mode="write", scopes=["/physical/workspace"], resources=[]))],
}

_REVIEW = _obj(dict(
    profile={"type": "string", "enum": ["text_only_review_v1", "repository_readonly_v1"]},
    model={**LINE(160), "description": "Optional. Omit it to use the model the client CLI has already chosen."},
    rules={"type": "array", "items": LINE(1000), "maxItems": 32},
    repository={"type": "string", "pattern": r"/[^\x00-\x1f\x7f]*", "maxLength": 1000},
    commit={"type": "string", "pattern": r"[0-9a-f]{40}|[0-9a-f]{64}"},
    evidence={"type": "array", "maxItems": 128, "items": _obj(dict(
        source_path={"type": "string", "pattern": r"/[^\x00-\x1f\x7f]*", "maxLength": 1000},
        content={"type": "string", "maxLength": 98304},
        sha256={"type": "string", "pattern": r"[0-9a-f]{64}"}), required=("source_path", "content", "sha256"))}),
    required=("profile",))

_ASK = {**_obj(dict(
    folder={"type": "string", "pattern": r"/[^\x00-\x1f\x7f]*", "maxLength": 1000,
         "description": "Absolute folder the client starts in; any path, also outside Solar. Omit it for the workspace."},
    model={**LINE(160), "description": "Optional. Omit it to use the model the client CLI has already chosen."})),
    "description": "What makes the task a question: the client is asked for its read-only mode (a request, not a "
                   "guarantee: a client's own settings can still allow writes, e.g. Codex with on-request approvals and an automatic reviewer) and it needs no task.authorize_run only while the folder it starts in and every declared "
                   "path are the workspace or inside it; anything else waits. Pass {} to ask in the "
                   "workspace. A declared read (access_policy mode read) with a provider and instructions, no schedule and no "
                   "exclusive resources, is treated as the same question. Any other task without ask is an ordinary task, "
                   "not a question and not read-only. "
                   "Use it for own content only: external or untrusted content goes through review with "
                   "profile repository_readonly_v1."}

_REVIEW_BATCH = _obj(dict(repository=_REVIEW["properties"]["repository"],
    commit=_REVIEW["properties"]["commit"], reviews={"type": "array", "minItems": 1, "maxItems": 5,
        "items": _obj(dict(key=SLUG, title=_TITLE, instructions=_INSTRUCTIONS,
                           provider={"type": "string", "enum": ["claude", "codex", "agent", "agy"]}, model=_REVIEW["properties"]["model"],
                           rules=_REVIEW["properties"]["rules"]),
                      required=("key", "title", "instructions", "provider"))}),
    required=("repository", "commit", "reviews"))

_STATE_HOME = {"type": "string", "minLength": 1, "maxLength": 80, "pattern": r"[A-Za-z0-9][A-Za-z0-9._-]*",
               "description": "Opt-in. The plain name of a skill of `planet` (which is then required) whose official state "
                              "folder the unattended task may also write to, nowhere else outside the workspace. The skill "
                              "must declare `state_home: true` itself; the worker and the router resolve the folder, MCP "
                              "only stores the name. Shown in the approval; changing it needs a new approval (a queued task "
                              "returns to draft). Refused with state_home_invalid on reviews, questions, app/voice preparation tasks, "
                              "executor: local tasks, and a name that is not plain."}

_STATE_HOME_UPDATE = {**_STATE_HOME, "minLength": 0, "pattern": r"([A-Za-z0-9][A-Za-z0-9._-]*)?",
                      "description": _STATE_HOME["description"] + " An empty string removes it (a material change; on a task "
                                                                          "without one it is no_changes only when it is the only change asked; with another change that one is applied). Refused with state_home_invalid on a task that uses "
                                                                          "executor: local, and when the effective skill or planet name is not plain "
                                                                          "(e.g. stored by an import) unless the edit replaces or clears it."}

_CAPACITY = {"type": "integer", "minimum": 1, "maximum": 5}

_NOTIFY_WHEN = {
    "type": "array", "uniqueItems": True, "maxItems": 2,
    "items": {"type": "string", "enum": ["completed", "delivery", "failed"]},
    "description": "When the configured chat is told, without confirming the text (a system notice, not a message "
                   "to third parties): completed, delivery (opt-in, quiet) and failed (adds the one-line reason). "
                   "`completed` and `delivery` are mutually exclusive: asking for both is refused. "
                   "`delivery` also works on a question (`ask`), which then records the delivery of each run; it is refused on a review, which keeps no `## Delivery`. "
                   "`[completed]` alone is stored as `completed,-failed` and stays silent when the task fails; "
                   "a bare `completed` written by older tasks also reports failures; `[completed, failed]` "
                   "reports both. `delivery` is opt-in and quiet: a successful run is announced only when ITS OWN "
                   "<delivery> block is non-empty (the block is the message; no block, or an empty one, sends nothing, "
                   "whatever an earlier run delivered); it combines with `failed` and not with `completed`, and on its "
                   "own a failure stays silent. A recurring task is told once per run. An empty "
                   "list turns off these notices. The wait for task.authorize_run is announced for every task, "
                   "whatever this list says. Editing it follows the usual rules: a queued task returns to draft.",
}

OPERATIONS: dict[str, Operation] = {op.name: op for op in (
    Operation(
        "task.create", A2, "Create a draft task (or a draft revision), and queue it when queue is true. "
        "With ask it puts a question to one AI client and asks it for its read-only mode (a request, not a "
        "guarantee: a client's own settings can still allow writes, e.g. Codex with on-request approvals and an automatic reviewer): provider codex, claude, agy (Antigravity) or agent (Cursor). "
        "A declared read with a provider and instructions is the same question; any other task without ask "
        "is not a question and not read-only. "
        "Use ask for own content only; external or untrusted content goes through review with "
        "profile repository_readonly_v1.",
        _obj(dict(title=_TITLE, instructions=_INSTRUCTIONS, object=LINE(500), scope=LINE(500),
                  effect=LINE(500), priority=_PRIORITY, provider=SLUG, planet=SLUG, agent=SLUG,
                  responsibility=SLUG, notify_when=_NOTIFY_WHEN, revises_task_id=TASK_ID, access_policy=_ACCESS, subtask_policy=_WRITING_SUBTASK_POLICY, review=_REVIEW, review_batch=_REVIEW_BATCH, ask=_ASK, state_home=_STATE_HOME,
                  queue={"type": "boolean", "description": "Queue it right away, as task.approve would. For work "
                         "that should run now; a risky task still waits for task.authorize_run."}),
             required=("title", "instructions")),
        errors=("task_not_found", "revision_unsupported", "access_policy_invalid", "review_input_invalid",
                "state_home_invalid", "subtask_policy_invalid"),
        client_consent=True,
        effects="Writing subtask_policy v2 is validated before storage; a writing parent requires task.authorize_run. "
                "Writes one draft row. " + _APPROVED_ONLY + " revises_task_id copies "
                "configuration, schedule and access declaration from that task and leaves it untouched. "
                "access_policy declares what the task reads or writes; a task that declares nothing runs alone."),
    Operation(
        "task.update", A2, "Edit the content of a draft, planned or queued task.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION, title=_TITLE,
                  instructions=_INSTRUCTIONS, object=LINE(500), scope=LINE(500), effect=LINE(500),
                  priority=_PRIORITY, provider=SLUG, planet=SLUG, agent=SLUG,
                  responsibility=SLUG, notify_when=_NOTIFY_WHEN, access_policy=_ACCESS, subtask_policy=_WRITING_SUBTASK_POLICY, review=_REVIEW,
                  review_batch=_REVIEW_BATCH, ask=_ASK, state_home=_STATE_HOME_UPDATE),
             required=("task_id", "expected_row_version")),
        errors=("task_not_found", "task_changed", "task_active_immutable", "task_not_editable", "review_input_invalid",
                "no_changes", "access_policy_invalid", "state_home_invalid", "subtask_policy_invalid"),
        client_consent=True,
        effects="When subtask_policy is supplied, subtask_policy_change returns canonical before/after, changed and approval_withdrawn plus the next approval step. "
                "subtask_policy v2 is material: changing it withdraws approval and run authorization; "
                "it must remain covered by the parent's effective write access. Rewrites the draft. A planned task returns to draft. A queued task that is only "
                "renamed keeps its place and its approval; equivalent policy representations also retain approval "
                "if the rest of the edit preserves approved content. A material change returns it to draft and "
                "withdraws the approval. Results, delivery and errors of earlier runs are kept. "
                + _APPROVED_ONLY),
    Operation(
        "task.schedule", A2, "Set the schedule and recurrence of a draft, planned or queued task.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION, scheduled_time=_TIME,
                  scheduled_weekdays={"type": "array", "items": _WEEKDAY, "minItems": 1,
                                      "maxItems": 7, "uniqueItems": True},
                  scheduled_timezone=_ZONE, recurring={"type": "boolean"},
                  recurring_max_runs={"type": "integer", "minimum": 0, "maximum": 10000}),
             required=("task_id", "expected_row_version")),
        errors=("task_not_found", "task_changed", "task_active_immutable", "task_not_editable",
                "no_changes", "schedule_invalid"),
        client_consent=True,
        effects="Stores the schedule. A queued task returns to draft and loses its approval; run "
                "counters and the last run time are kept. " + _APPROVED_ONLY),
    Operation(
        "task.approve", A2, "Move a draft or planned task to the queue.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION),
             required=("task_id", "expected_row_version")),
        errors=("task_not_found", "task_changed", "task_state_refused"),
        refuses_mandate=True,
        client_consent=True,
        effects="Queues the task as it is stored now; a later edit invalidates this approval. A task the "
                "executor does not confine to a verified read-only profile then waits (awaiting_approval) for "
                "task.authorize_run. "
                "Refuses a revision while the task it replaces can still run."),
    Operation(
        "task.authorize_run", A2, "Authorize a queued high-risk task to run, as stored now.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION),
             required=("task_id", "expected_row_version")),
        errors=("task_not_found", "task_changed", "task_state_refused", "task_authorization_not_required"),
        refuses_mandate=True,
        pre_confirm=_pre_authorize_run,
        effects="A task queued without a form whose execution is not confined by a verified restricted "
                "profile waits (awaiting_approval) until this runs. Bound to the approved content: an edit "
                "withdraws it. Read-only reviews with a verified profile never need it."),
    Operation(
        "task.return_to_draft", A2, "Return a queued or failed task to draft, keeping its id and history.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION),
             required=("task_id", "expected_row_version")),
        errors=("task_not_found", "task_changed", "task_state_refused"),
        client_consent=True,
        effects="Only a queued or failed task, without queueing failed work first. Its approval is withdrawn (the previous digest stays in the "
                "audit), the worker can no longer claim it and it needs task.approve to be queued "
                "again. Body, schedule, run counters and history are kept. " + _APPROVED_ONLY),
    Operation(
        "task.cancel", A2, "Cancel a queued task, or request cancellation of an active one.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION),
             required=("task_id", "expected_row_version")),
        errors=("task_not_found", "task_changed", "task_state_refused"),
        client_consent=True,
        effects="A queued task becomes cancelled; an active one stays active until the worker stops."),
    Operation(
        "task.requeue", A2, "Requeue a failed task only while its content approval is valid.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION),
             required=("task_id", "expected_row_version")),
        errors=("task_not_found", "task_changed", "task_state_refused", "task_approval_required"),
        client_consent=True,
        effects="With valid content approval, moves the task from error to queued, drops the generated "
                "execution error and preserves execution consent. With absent, legacy or mismatching "
                "approval, leaves the task in error and returns task_approval_required with "
                "readiness.next_operation set to task.return_to_draft."),
    Operation(
        "continuation.prepare", A2,
        "Prepare ONE ordinary one-off draft task together with the wait for a human decision about one exact "
        "proposal, atomically and idempotently. It never queues, approves or runs anything.",
        _obj(dict(title=_TITLE, instructions=_INSTRUCTIONS, planet=SLUG, work_ref=_REF, step_id=_REF,
                  proposal_ref=_REF, proposal_digest=_HEX64,
                  claim_before={"type": "string", "minLength": 20, "maxLength": 40,
                                "description": "Optional ISO-8601 time with a time zone. The FIRST claim must happen "
                                               "strictly before it; it does not limit provider start, adoption or "
                                               "completion."},
                  escalation_ref=_REF, object=LINE(500), scope=LINE(500), effect=LINE(500), priority=_PRIORITY,
                  provider=SLUG, agent=SLUG, responsibility=SLUG, notify_when=_NOTIFY_WHEN,
                  access_policy=_ACCESS,
                  question={"type": "string", "minLength": 1, "maxLength": 1000,
                            "description": "Optional question for the person, plain text. Solar sends it to the "
                                           "configured Telegram chat and records it; the answer (yes or no, with an "
                                           "optional comment, or a plain comment) comes back through the wait."}),
             required=("title", "instructions", "planet", "work_ref", "step_id", "proposal_ref", "proposal_digest",
                       "object", "scope", "effect")),
        errors=("continuation_conflict", "continuation_invalid", "continuation_planet_unknown",
                "continuation_task_kind_unsupported", "continuation_identity_mismatch", "access_policy_invalid"),
        client_consent=True,
        effects="One transaction stores the draft task, its continuation row, the task event and the audit. The "
                "occurrence is (workspace, planet path, work_ref, step_id): an identical retry returns the same ids "
                "and changes nothing, even after the task completed; the same key with different content is "
                "refused with continuation_conflict. Workspace and planet identity are derived by the server. Only "
                "ordinary one-off tasks are supported: no recurrence, parent/child, review, question, local "
                "executor, subtask policy or state home. " + _APPROVED_ONLY),
    Operation(
        "continuation.resolve", A2,
        "Record approve or reject for the exact prepared proposal, after native confirmation, with a durable receipt.",
        _obj(dict(task_id=TASK_ID, outcome={"type": "string", "enum": ["approve", "reject"]},
                  request_key=SLUG, proposal_digest=_HEX64, task_fingerprint=_TASK_FINGERPRINT,
                  expected_revision={"type": "integer", "minimum": 1,
                                     "description": "revision read from solar_search view=continuation."}),
             required=("task_id", "outcome", "request_key", "proposal_digest", "task_fingerprint",
                       "expected_revision")),
        errors=("continuation_not_found", "continuation_already_resolved", "continuation_receipt_conflict",
                "continuation_proposal_mismatch", "continuation_fingerprint_mismatch", "continuation_revision_stale",
                "continuation_recovery_required", "continuation_task_state_ineligible", "continuation_expired",
                "continuation_row_missing", "continuation_policy_removed", "continuation_binding_diverged",
                "continuation_identity_mismatch", "continuation_task_kind_changed",
                "continuation_fingerprint_diverged", "continuation_confirmation_unavailable",
                "continuation_confirmation_mismatch", "approval_not_native", "approval_required"),
        native_only=True, pre_confirm=_pre_continuation_resolve,
        effects="Needs the client's native confirmation of this exact decision: dismissing the form leaves the wait "
                "unchanged and is not a rejection. The MCP operation has no generic or agent-supplied approval; the other human paths (a reply through the gateway, `solar approve continuation.resolve` in a terminal) are not this operation and write the same decision with their own `via`. The "
                "resolution and its receipt commit together; no transaction is open while the human decides. Once "
                "approve or reject is committed, new resolutions are refused as already resolved. Recovery after a "
                "lost response: solar_search scope=tasks task_id=<id> view=continuation decision_key=<request_key> "
                "(read-only; if no receipt exists the decision is unconfirmed, whatever happened to the grant). "
                "Approving does not queue, approve or run the task, and is not task.authorize_run."),
    Operation(
        "task.wait", A0, "Wait for one task to reach a terminal status and return its result view.",
        _obj(dict(task_id=TASK_ID,
                  timeout_seconds={"type": "integer", "minimum": 1, "maximum": 90,
                                   "description": "Cap per call, below the client request "
                                   "timeouts; a still-running task returns its status and "
                                   "next, never an error. Default 60."},
                  poll_seconds={"type": "integer", "minimum": 1, "maximum": 30,
                                "description": "Slice between reads; defaults to 1 s."}),
             required=("task_id",)),
        errors=("task_not_found", "invalid_arguments"),
        effects="Read-only wait: no claim, no transition, no write. It waits inside one call up to "
                "timeout_seconds and answers with the final status and the task's result view; the "
                "result view is evidence of the run, not new authority."),
    Operation(
        "task.archive", A2, "Archive a task, keeping its row, events and body.",
        _obj(dict(task_id=TASK_ID, expected_row_version=ROW_VERSION, reason=LINE(300)),
             required=("task_id", "expected_row_version", "reason")),
        errors=("task_not_found", "task_changed", "task_state_refused"),
        client_consent=True,
        effects="A queued task, a recurrence waiting for its next run included, is cancelled and "
                "archived in one step. Refused while the task is active, while another task waits "
                "on it, or while its subtasks run."),
    Operation(
        "async_execution.propose", A2,
        "Prepare the next revision of the async execution configuration (capacity and limits) as a readable file.",
        _obj(dict(global_capacity=_CAPACITY,
                  provider_limits={"type": "array", "maxItems": 16, "items": _obj(
                      dict(provider=SLUG, limit=_CAPACITY), required=("provider", "limit"))},
                  exclusive_wait_seconds={"type": "integer", "minimum": 1, "maximum": 86400},
                  enabled_reader_profiles={"type": "array", "items": SLUG, "maxItems": 16,
                                           "uniqueItems": True}),
             required=("global_capacity",)),
        errors=("policy_invalid", "proposal_published_unaudited", "state_unavailable"),
        effects="Writes <runtime>/async-tasks/config/async-execution.json with the next revision. "
                "The file is only a proposal: nothing changes until async_execution.apply applies it. "
                "Fields not named keep the applied values. If the final commit fails after the file was "
                "replaced, the result is proposal_published_unaudited: the file is in place but its audit "
                "event was not recorded; do not propose it again."),
    Operation(
        "async_execution.apply", A2,
        "Apply a prepared revision of the async execution configuration to the runtime.",
        _obj(dict(revision={"type": "integer", "minimum": 1, "maximum": 1_000_000},
                  proposal_digest={"type": "string", "minLength": 64, "maxLength": 64,
                                   "pattern": r"[0-9a-f]{64}"}),
             required=("revision", "proposal_digest")),
        errors=("proposal_missing", "proposal_changed", "policy_invalid", "state_unavailable"),
        effects="Replaces the applied policy in one transaction if the file still holds exactly the "
                "approved revision and digest and validates; otherwise the applied policy stays. Every "
                "claim reads the applied revision. Lowering the capacity never stops a running task."),
    Operation(
        "telegram.send", A2, "Send one Telegram message as the Solar runtime.",
        _obj(dict(text={"type": "string", "minLength": 1, "maxLength": 4096},
                  chat_id={"type": "string", "maxLength": 33, "pattern": r"-?\d{1,20}|@[A-Za-z0-9_]{5,32}"},
                  parse_mode={"type": "string", "enum": ["Markdown", "HTML"]}),
             required=("text", "chat_id")),
        errors=("chat_id_required", "operation_failed"),
        external_communication=True, pre_confirm=_require_chat,
        effects="Sends outside the machine. The approval covers this exact text and chat."),
    Operation(
        "browser.probe", A0, "Read a built-in browser fixture in an isolated headless Chrome.",
        _obj({}),
        errors=("browser_unavailable", "browser_probe_failed"),
        effects="Starts Chrome with a disposable profile and reads a fixed synthetic page. "
                "Accepts no URL, session, selector, script or browser arguments."),
    Operation(
        "browser.read", A0,
        "Run one browser read the owner registered: one origin, a pinned script, declared fields (A0 = the registration is the authorization).",
        _obj(dict(read=SLUG), required=("read",)),
        errors=("browser_read_not_registered", "browser_read_invalid", "browser_read_changed",
                "browser_unavailable", "browser_scope_denied",
                "browser_read_refused", "browser_read_failed"),
        effects="Opens one tab on the registered origin in the Solar browser profile, runs the owner's "
                "pinned script there and returns only its declared fields, under {read, data}. If exactly "
                "one page tab of that origin is already on the registered page (Chrome pathname "
                "compare) it is reused as it is: no navigation, no request interception, never "
                "closed. In every other case (no such tab, several, or a tab on another page) it "
                "opens a tab of its own and closes it afterwards (if the registry entry says "
                "focus: true, that tab also sees itself visible and focused; off by default): the "
                "user's tabs are never navigated. The "
                "caller supplies a name and nothing else: no URL, script, selector or argument. A0 "
                "here means the owner's registration is the authorization: Solar pins the script and "
                "filters the navigation and the output, but does not verify that the script only "
                "reads. While the read runs in a tab of its own, navigation outside the origin is "
                "refused (on a reused tab only the wrapper's origin gate applies) and a script that "
                "changed since it was registered does not run. The wrapper runs the script only on the "
                "registered origin; three identical results in a row settle the read. See SKILL.md, "
                "Where the guarantee ends."),
    Operation(
        "action.run", A3, "Run one registered action of one registered action skill under a live mandate.",
        _obj(dict(skill=SLUG, action=SLUG, mandate=SLUG, automated={"type": "boolean"}),
             required=("skill", "action")),
        errors=("skill_not_registered", "action_not_allowed", "mandate_denied", "mandate_mismatch"),
        effects="Runs the command registered for that skill. Instruction skills are not reachable."),
)}

HANDLERS: dict[str, Callable[[dict], dict]] = {
    "task.create": _do_task_create,
    "task.update": _do_task_update,
    "task.schedule": _do_task_schedule,
    "task.approve": _do_task_approve,
    "task.authorize_run": _do_task_authorize_run,
    "task.return_to_draft": _do_task_return_to_draft,
    "task.cancel": _do_task_cancel,
    "task.requeue": _do_task_requeue,
    "task.wait": _do_task_wait,
    "task.archive": _do_task_archive,
    "continuation.prepare": _do_continuation_prepare,
    "continuation.resolve": _do_continuation_resolve,
    "async_execution.propose": _do_async_propose,
    "async_execution.apply": _do_async_apply,
    "telegram.send": _do_telegram_send,
    "browser.probe": _do_browser_probe,
    "browser.read": _do_browser_read,
    "action.run": _do_action_run,
}


def error_code(exc: Exception) -> str:
    """Stable code for a failure; the message stays human."""
    import solar_state

    if isinstance(exc, OperationError):
        return exc.code
    if isinstance(exc, solar_state.ContinuationError):
        return exc.code
    if isinstance(exc, solar_state.TaskChanged):
        return "task_changed"
    if isinstance(exc, solar_state.PolicyInvalid):
        return "policy_invalid"
    if isinstance(exc, solar_state.TransitionRefused):
        return "task_state_refused"
    if isinstance(exc, solar_state.StateUnavailable):
        return "state_unavailable"
    if isinstance(exc, solar_state.StateError):
        return "state_refused"
    return "operation_failed"
