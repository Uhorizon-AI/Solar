# Task spec and RFC: inherited native writing subtasks

**Triage level:** standard
**Date:** 2026-12-03
**Status:** implemented; exact-SHA validation recorded in PR #200
**Issue:** https://github.com/Uhorizon-AI/Solar/issues/199

## Objective

Allow an approved parent to select writing children at runtime, preserving its bounded authority and the existing sequential wait/synthesis lifecycle.

## Scope

- Change state policy validation/materialization/provenance, the worker and router launch boundary, `create.sh`, execution identity, MCP `task.create` / `task.update`, documented operation contracts, and regression tests.
- Preserve v1 restricted review batches, production capacity 1, native client sandbox settings, real login/configuration, and the runtime state lock location.
- No installation, release, merge, external delivery, or new provider access.

## Acceptance criteria

- ✅ A v2 policy approves an exact catalog of at most five writing templates; the parent selects a nonempty subset at runtime.
- ✅ The parent must have declared writing access covering the workspace and every child resource, plus valid execution consent. Children receive their own immutable approval and derived provenance.
- ✅ Materialization is atomic and idempotent; another declaration cannot replace the saved plan. Claims and launches revalidate revocation, provider, access and parent consent.
- ✅ Children have no grandchildren or external delivery. The parent waits and synthesizes once, using existing capacity admission.
- ✅ Provider-side `create.sh` fails before runtime discovery with guidance to return `<subtasks>`. Legacy parent/key options also fail explicitly.
- ✅ `SOLAR_TASK_ID` accompanies `SOLAR_TASK_TOKEN` in both executor entry points.
- ✅ Focused regression tests and required skill validation pass. Published CI gates the updated SHA separately.

## Operator completion (issue #199)

The engine at `fe495e9` was functional but incomplete: the MCP operator rejected
`subtask_policy` with `arguments.task.create.subtask_policy: not accepted`.
Policies injected directly into internal state were not acceptance evidence for
the operator workflow. This issue is complete only with the MCP surface.

The same v2 policy object is now accepted by `task.create` and `task.update`.
Preparation validates canonical engine shape and effective parent coverage before
persisting any task; exact templates also fit the executor parser. Questions,
reviews, v1 batches and writer policies use separate routes. Revisions retain v2
bounds, while material updates invalidate approval and run authorization. Full
examples are returned by both operation contracts. A policy never authorizes
execution merely by being stored or queued.

Acceptance exercises a parent created through MCP, explicit authorization,
`<subtasks>` declarations, a native-client double writing an isolated marker,
and parent synthesis. Negative cases cover mismatched templates, narrower scope,
missing parent coverage, material policy edits and fresh run authorization.
The one-off real provider run below completed through the updated MCP server.
Its verified task/result and marker digest are attached to the PR. No release or
merge is part of this validation.

## RFC decision: provider boundary

The existing native clients start in the workspace, not a declared subdirectory. A smaller declared scope does not confine their edit tools. Do not silently interpret a planet directory as a sandbox.

The first writing route therefore accepts exactly the physical workspace as its write ceiling. The parent must explicitly cover that same physical directory. Child resource names must be a subset of the parent's resources. No external `state_home`, local executor, restricted reader profile, provider-selection override or provider command override is inherited. A v2 policy is distinguished from existing v1 review batches; review inputs are not repurposed as writing instructions.

| Provider | Writing children in this change | Evidence and limit |
|---|---|---|
| Claude, macOS | Existing native whole-workspace command | `2026-11-05-native-client-sandbox-133.md`; `acceptEdits`, native sandbox enabled, no unsandboxed fallback. |
| Codex, macOS | Existing native whole-workspace command | Same baseline and `2026-11-05-codex-approval-never-137.md`; `workspace-write`, approvals `never`. User-configured extra writable roots remain a client limit inherited from the parent. |
| Cursor (`agent`), macOS | Existing native whole-workspace command | Same baseline; `--sandbox enabled`, without `-f`. |
| Antigravity (`agy`), macOS | Existing native whole-workspace command | `2026-11-05-antigravity-native-sandbox-136.md`; `--sandbox --mode accept-edits`, no bypass flag. Its existing `.git` protection limits remain documented. |
| Linux / other writers | Refused | No new platform or writer confinement is claimed. |

This inherits the parent's native permission environment. It does not replace the client's sandbox or guarantee isolation from user-configured extra allow rules, MCP effects, temporary folders, or hard links. Those existing client limits remain documented in `docs/solar-scope-and-enforcement.md`. `access_policy.resources` reserves Solar resources, not client/network permissions. Changing user configuration during a parent/child run is outside this inheritance contract. This change performs no new live-client confinement measurements; the tests use isolated state and executable doubles. A narrower scope or another platform/provider requires its own measured adapter/RFC before enabling it.

Provider configuration is inherited exactly: a pinned parent pins its children; an automatic parent leaves the child provider absent so the configured priority is resolved at execution, restricted to the approved `providers` ceiling. Explicit child overrides are rejected, including pinning an automatic parent. Omitted, empty and JSON null declarations all mean inherit. A failed automatic candidate can fall through to the next approved native client, with authority revalidated before every attempt. Pinned failures never fall back. The writer route reads runtime priority without triggering legacy configuration migration; migration belongs to the normal client/setup workflow and never expands the approved provider ceiling. Failed automatic attempts can leave partial edits; they are not rolled back before fallback, so approved writing instructions should be idempotent.

The native writing route passes only the approved child definition, framed as literal prompt data so a leading dash cannot become a client option. The v2 parser accepts omitted, empty, whitespace-only and JSON null providers as inheritance; v1 validation stays unchanged. Caller text, JIT, global system prompts, history and continuity are not loaded, and conversation/summary/continuity writers are never called. Results return to the executor and parent. Regression tests exercise the real parent prompt through the parser and materialization, provider modes and fallback, revocation between attempts, conversational side-effect refusals, and native argv with executable client doubles.

## Policy example

Set `access_policy` on the parent to the same write policy as `max_access` below (the workspace value must be its real absolute path). The parent may pin any provider in the approved list or omit `provider` for runtime-priority selection; parent `object`, `scope` and `effect` must match the policy. Approve the stored task and, when requested, authorize that exact run with `task.authorize_run`.

```json
{
  "version": 2,
  "max_children": 2,
  "providers": ["claude", "codex", "agent", "agy"],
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
[{"title":"Product","body":"Update the local product report."}]
</subtasks>
```

Instructions, scopes and providers are never invented at materialization. A changed definition requires approval again. Existing v1 review batches keep their immutable envelope contract and do not gain writing access.

## Checks to run

```bash
uv run --project core/tests pytest core/tests/skills/solar-state core/tests/skills/solar-async-tasks core/tests/skills/solar-router core/tests/skills/solar-mcp -q
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-mcp /tmp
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

Writing regression tests, provider argv boundary tests and skill package validation passed with isolated runtimes and executable client doubles. They cover prompt/parser/materialization round trips, omitted/empty/whitespace/null providers with pinned and automatic parents, fallback bounded by approved providers, revocation between attempts, absence of Solar conversational inputs/writes, literal dash-prefixed prompts, workspace paths containing spaces, and all four native client argv contracts. Full state/router and published CI outcomes are recorded in PR #200 against its final SHA. The development checkout is not the installed runtime.


## Native consent and executable templates

The native `task.authorize_run` form shows the full canonical v2 policy, including every exact child instruction, provider ceiling and write ceiling. Create, approve, update and requeue use the client tool permission, without an extra form. The actual `task.update` result includes canonical `subtask_policy_change` before/after, whether the policy changed, whether queued approval was withdrawn, and the next approval step. Equivalent policy representations retain approval. Templates whose instructions would be normalized by `definition_text` (for example a redundant same-title Markdown heading) are rejected before create/update stores anything. English/Spanish confirmation regressions distinguish child-only edits beyond the ordinary instruction excerpt.

## Real MCP validation, 2026-12-03

- Preparation: registered `task.create` over JSON-RPC stdio against the implementation checkout at `ef8b8366ec04c138b045cec44838654b7a1e10e2`; the installed worker remained `fe495e9`. No global installation update or direct state injection was used.
- Version boundary: subsequent changes add the exact-definition rejection and full native consent display; the successful live template is unaffected. The live run demonstrates preparation and execution at the versions above, not a second live execution of the later consent renderer. Automated regression tests cover those later changes.
- Parent: `48a6583d-78be-42d9-a2bc-ebd8e083e24e`, one-off, approved one-child writing policy, explicit Claude provider, no notifications.
- Execution: native `task.authorize_run` confirmation was accepted. The initial confirmation had timed out without executing; the same prepared task was authorized, not duplicated.
- Child: `b1e135a4-ff47-4eca-96e6-eb5e04a2a916`, completed under derived parent authority. The parent declared it through `<subtasks>`, parked, resumed after completion and synthesized the child result; parent status is `completed`.
- Artifact: `issue-199-mcp-validation-84a68aaa43cb.txt`, relative to the workspace root. Independently read after completion: exactly `solar-199-mcp-e2e-ok` plus one newline (21 bytes).
- SHA-256: `dff5b7588a20d1fd3bf8bbf98e5ecaad1c1ad58bc1bc593dc87bd0741f80cef8`.
- No child external delivery, merge or release occurred. This real run is distinct from the integration tests, whose provider and lifecycle boundaries use isolated doubles.
