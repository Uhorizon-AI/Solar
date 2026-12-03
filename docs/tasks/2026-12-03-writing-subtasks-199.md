# Task spec and RFC: inherited native writing subtasks

**Triage level:** standard
**Date:** 2026-12-03
**Status:** implemented; published CI pending
**Issue:** https://github.com/Uhorizon-AI/Solar/issues/199

## Objective

Allow an approved parent to select writing children at runtime, preserving its bounded authority and the existing sequential wait/synthesis lifecycle.

## Scope

- Change state policy validation/materialization/provenance, the worker and router launch boundary, `create.sh`, execution identity, documentation and regression tests.
- Preserve v1 restricted review batches, production capacity 1, native client sandbox settings, real login/configuration, and the runtime state lock location.
- No installation, release, merge, external delivery, or new provider access.

## Acceptance criteria

- ✅ A v2 policy approves an exact catalog of at most five writing templates; the parent selects a nonempty subset at runtime.
- ✅ The parent must have declared writing access covering the workspace and every child resource, plus valid execution consent. Children receive their own immutable approval and derived provenance.
- ✅ Materialization is atomic and idempotent; another declaration cannot replace the saved plan. Claims and launches revalidate revocation, provider, access and parent consent.
- ✅ Children have no grandchildren or external delivery. The parent waits and synthesizes once, using existing capacity admission.
- ✅ Provider-side `create.sh` fails before runtime discovery with guidance to return `<subtasks>`. Legacy parent/key options also fail explicitly.
- ✅ `SOLAR_TASK_ID` accompanies `SOLAR_TASK_TOKEN` in both executor entry points.
- ⬜️ Focused tests and required skill validation pass; CI validates the published SHA.

## RFC decision: provider boundary

The existing native clients start in the workspace, not a declared subdirectory. A smaller declared scope does not confine their edit tools. Do not silently interpret a planet directory as a sandbox.

The first writing route therefore accepts exactly the physical workspace as its write ceiling. The parent must explicitly cover that same physical directory. Child resource names must be a subset of the parent's resources. No external `state_home`, local executor, restricted reader profile, provider switch or provider command override is inherited. A v2 policy is distinguished from existing v1 review batches; review inputs are not repurposed as writing instructions.

| Provider | Writing children in this change | Evidence and limit |
|---|---|---|
| Claude, macOS | Same client and whole workspace only | Existing shell and edit-tool measurements in `2026-11-05-native-client-sandbox-133.md`; launch retains `acceptEdits`, native sandbox enabled, no unsandboxed fallback, real login/config. No new sandbox flags or credential handling. |
| Claude, Linux | Refused | Missing-backend fail-closed behavior has not been measured on Linux. |
| Codex | Refused | Its effective user configuration may add writable roots; no verified bounded writer adapter in this change. |
| Cursor / Antigravity / other clients | Refused | No verified scoped writer adapter; no fallback to another client. |

This inherits the parent's native permission environment. It does not replace the client's sandbox or guarantee isolation from user-configured extra allow rules, MCP effects, temporary folders, or hard links. Those existing client limits remain documented in `docs/solar-scope-and-enforcement.md`. `access_policy.resources` reserves Solar resources, not client/network permissions. Changing user configuration during a parent/child run is outside this inheritance contract. This change performs no new live-client confinement measurements; the tests use isolated state and executable doubles. A narrower scope or another platform/provider requires its own measured adapter/RFC before enabling it.

## Policy example

Set `access_policy` on the parent to the same write policy as `max_access` below (the workspace value must be its real absolute path). Parent `provider` must be `claude`; parent `object`, `scope` and `effect` must match the policy. Approve the stored task and, when requested, authorize that exact run with `task.authorize_run`.

```json
{
  "version": 2,
  "max_children": 2,
  "providers": ["claude"],
  "object": "weekly report",
  "scope": "Update approved local reports",
  "effect": "Local report files",
  "max_access": {
    "version": 1,
    "mode": "write",
    "scopes": ["/absolute/physical/workspace"],
    "resources": []
  },
  "templates": [
    {"key": "product", "title": "Product", "instructions": "Update the local product report.", "inputs": []},
    {"key": "finance", "title": "Finance", "instructions": "Update the local finance report.", "inputs": []}
  ]
}
```

The parent can return just the required item, with the exact approved instruction:

```text
<subtasks>
[{"title":"Product","body":"Update the local product report.","provider":"claude"}]
</subtasks>
```

Instructions, scopes and providers are never invented at materialization. A changed definition requires approval again. Existing v1 review batches keep their immutable envelope contract and do not gain writing access.

## Checks to run

```bash
uv run --project core/tests pytest core/tests/skills/solar-state core/tests/skills/solar-async-tasks core/tests/skills/solar-router -q
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-state /tmp
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-async-tasks /tmp
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-router /tmp
solar client sync
```

## References

- Repo policy: `CONTRIBUTING.md`
- Native sandbox evidence: `docs/tasks/2026-11-05-native-client-sandbox-133.md`
- Task contract: `core/skills/solar-async-tasks/references/task-with-subtasks.md`
- Admission and revocation: `core/docs/execution-reservations.md`

## Completion evidence

109 focused authorization, worker, router and subtask regression tests passed on macOS, using isolated runtime state and provider doubles. All three modified skills passed package validation; shell syntax and `git diff --check` passed. Published CI remains the full-suite gate. The development checkout is not the installed runtime.
