# Reference: Task with Subtasks

A parent declares an approved batch, waits for its independent children, then
synthesizes their terminal results in the same task. Independence alone does
not permit parallel execution: all claims share capacity, resources and access
admission. In the shipped policy production capacity is 1 and reader profiles
are disabled; both are configurable (see the async-tasks `SKILL.md`; raising capacity
alone does not give concurrency).

## Prepare and approve before execution

Capture evidence in a separately authorized preparation step. Build canonical
review envelopes with `execution_profiles.build_review_envelope_v1`, then include
the complete immutable catalog and its digest in the parent's material fields.
Approve a bounded `subtask_policy`: three initial children, never more than five,
allowed providers, exact instruction templates and input digests, object, scope,
effect and maximum access. A legacy parent without this policy authorizes no
new children.

The catalog shape, template inputs and execution restrictions are specified in
[restricted text review](../../../docs/restricted-review-profile.md). Version 1 materializes only verified read-only review envelopes; it does not
inherit arbitrary parent writing permissions. Other-provider support follows the
restricted profile registry. See the writing route below for version 2.

## Declare only those approved definitions

Close execution 1 with one JSON block:

```text
<subtasks>
[
  {"title":"Review 0","body":"<exact approved instructions>","provider":"claude"},
  {"title":"Review 1","body":"<exact approved instructions>","provider":"claude"},
  {"title":"Review 2","body":"<exact approved instructions>","provider":"claude"}
]
</subtasks>
```

The title and body must identify one unique approved template. An omitted
provider uses its approved envelope's provider. Arbitrary instructions,
providers, inputs, access or extra fields do not create children. The parser
also enforces title/body length, a hard cap of five, and a single JSON list;
if several blocks appear the last one is parsed.

The worker calls `Session.materialize_children` with the parent's current token.
Solar-state validates and commits the whole batch, each child's own approval,
links and provenance, the saved declaration and `subtask_ids` atomically. Retrying
that declaration cannot duplicate rows or authorize changed children.
`subtask_authorization_required` rejects the batch at the parent; children do
not each notify. Do not write the queue or dispatch providers yourself.

## Wait and synthesize

The wrapper parks the parent with `blocked_by_task_ids`. The supervisor admits
each child through the common gate; the restricted worker verifies its approved
sources before launch. Children return text and consumption, with no new
subtasks, delivery actions or conversation/continuity writes. Changed or missing
evidence returns to preparation rather than granting the reader tools.

Only after all children are terminal does the worker serve `## Subtask results`
to the parent, one section per child with its status and output. Failed children
remain visible as failures. A missing child is reported explicitly. Result text
is bounded at 4000 characters and marked when truncated.

A transactional marker allows one synthesis attempt. An interrupted attempt
requires explicit recovery (`subtask_synthesis_uncertain`), not silent replay.
The parent produces the final artifact and delivery, identifying any failed or
uncovered part. The children never deliver to the origin chat.

`subtask_ids` is the active batch. `blocked_by_task_ids` is only the
wait condition and is removed on unblock; do not use it as an execution-2 signal.
`## Subtask results` is the synthesis input for that batch. Depth is one; a restricted child's
`<subtasks>` text is inert. Legacy children without recorded provenance do not
become executable merely because they name a parent.

A recurring parent is a continuation of the occurrence that materialized the
batch until that batch's synthesis has started. The continuation is claimed
when every child in the batch is terminal, including outside the schedule
window, and it does not rewrite `recurring_last_run`. Approval, run
authorization, cancellation, capacity, resources, access and any dependency
that is still open still apply. Completing the occurrence closes the batch:
the manifest, the synthesis marker, the saved plan and the active
authorization keys are cleared or retired, and `## Subtask results` is removed
from the live body, including headings the child wrote inside that block.
`task_links` and the retired authorization rows stay, so
the next occurrence creates new children instead of reusing the previous
results. A retired authorization key starts with `#retired.`, which is not a
legal template key. An open batch that is still waiting for `task.authorize_run`
does not move `recurring_last_run` when that wait expires. A synthesis that
already started still fails closed with `subtask_synthesis_uncertain` and is
not replayed. The automatic claim refuses that parent. A named claim may take
it for explicit recovery: it does not rewrite `recurring_last_run`, and
`synthesis_begin` still refuses a second attempt. If the executor dies after
the batch exists and before synthesis, the supervisor parks the parent on
those children instead of failing the occurrence.

## Writing children (policy version 2)

### Prepare through MCP

Pass `subtask_policy` as an object to `solar_execute operation=task.create` or
`task.update`. Read `solar_docs id=operation:task.create` / `task.update` for
closed schemas and complete examples. Do not write task state or use `create.sh`
from a provider. The operator validates the same canonical v2 engine policy,
exact unique templates (at most five), the physical workspace write ceiling,
parent write access/resources and matching object/scope/effect before storage.
Titles and instructions must fit the subtask parser and have no surrounding
whitespace. Writing policies cannot be combined with questions, reviews, review
batches, restricted profiles, local executors or state-home grants.

Create returns a draft; `queue: true` also approves its content. A writing parent
still needs `task.authorize_run` for the exact queued definition. A material
`task.update`, including changing the policy, returns a queued task to draft and
withdraws both content approval and run authorization. Reapprove and authorize it
again before execution. Effective fields are revalidated on every edit, so
changing access or provider cannot leave an uncovered policy. A revision of a
writing parent retains its bounded policy and starts without authorization.
The effective parent must cover an attached policy when using `task.update`;
access and policy can be changed together in that same material edit. Removal
via `null` is not supported; keep a bounded policy in revisions or create a new
ordinary task without a policy.

Example (replace `/physical/workspace` in both access declarations):

```json
{
  "operation": "task.create",
  "arguments": {
    "title": "One-off writing parent",
    "instructions": "Select the approved report, then synthesize.",
    "provider": "claude",
    "object": "local report",
    "scope": "Write the approved report",
    "effect": "Local report file",
    "access_policy": {"mode": "write", "scopes": ["/physical/workspace"], "resources": []},
    "subtask_policy": {
      "version": 2, "max_children": 1, "providers": ["claude"],
      "object": "local report", "scope": "Write the approved report", "effect": "Local report file",
      "max_access": {"version": 1, "mode": "write", "scopes": ["/physical/workspace"], "resources": []},
      "templates": [{"key": "report", "title": "Report", "instructions": "Write the approved local report.", "inputs": []}]
    }
  }
}
```

### Execute the approved batch

A v2 `subtask_policy` approves exact templates with empty `inputs`, a write
`max_access` and an approved native-provider ceiling. The parent chooses a
nonempty subset in its `<subtasks>` block. The title/body must exactly match an
approved template. Only one immutable batch is accepted; retries reuse its IDs.
The parent must explicitly declare writing access covering the physical workspace
and every child resource, matching object/scope/effect and valid run authorization.
The supported ceiling is exactly the physical workspace on macOS, with the existing
native client settings and real login. Claude, Codex, Cursor (`agent`) and
Antigravity (`agy`) use their existing measured native workspace commands.
Smaller scopes, Linux, providers without a measured native writer, external
state-home grants, local executors and command overrides are refused. These are limits, not permission to widen a narrow policy automatically.
Provider rationale, an executable policy example and measurement limits:
[writing-subtask RFC](../../../../docs/tasks/2026-12-03-writing-subtasks-199.md).

Provider selection is inherited, not chosen by the child. An explicit parent
provider is pinned in every child, with no fallback. Four declaration forms
mean inherit: omitted `provider`, JSON `null`, an empty string, or a string
containing only whitespace. A parent without a provider produces
children without a provider: at execution they try the configured priority in
order, limited to the approved `providers` ceiling and existing native writers.
Unavailable clients can fall through to the next approved candidate. A child
cannot override either mode. Failed attempts can leave partial edits; fallback
does not roll them back, so approved writing instructions should be idempotent.
A provider actually used by an automatic parent is
not a new pin: the approved parent configuration remains automatic.

Each child receives its own approval/digest and derived execution consent from the
parent. Parent revocation, edited definitions and lost run consent invalidate it
at claim and again at launch. Children run exclusively at the existing capacity
of 1, return only to the parent, and cannot declare another child batch. Their
router path sends only the approved definition, never loads JIT, global prompts,
history or continuity, and never saves conversations, summaries or continuity. Parent
wait/synthesis and cancellation use the same lifecycle as review batches.

Never call `create.sh` inside a provider to add children: it fails before opening
the runtime and points to `<subtasks>`. Its legacy `--parent-task-id` and
`--subtask-key` route is also refused, instead of creating nonexecutable rows.
`SOLAR_TASK_ID` identifies the currently executing task alongside
`SOLAR_TASK_TOKEN`; neither variable alone grants approval or authorizes a child.

The native `task.authorize_run` form shows the complete canonical writing policy and exact child instructions. `task.update` uses the client permission and returns `subtask_policy_change` with canonical before/after and approval withdrawal; equivalent representations retain approval. A redundant Markdown heading equal to the child title is rejected because the executable definition would strip it. For `task.update`, supply matching parent `object`/`scope`/`effect` and covering `access_policy` in the same call when attaching a policy to a parent that does not already have them; read its current `row_version` first.
