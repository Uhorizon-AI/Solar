# Task approval contract

What a queued task was approved with, and what the worker checks before it claims one.

## What is approved

`task.approve` and `task.create` with `queue: true` record, in the task's frontmatter (a task created queued by a local script with `task_create(status="queued")` records the first four only):

- `approved_digest`: `v2:` + sha256 of the material fields and the definition.
- `approved_definition`: the definition as approved (the snapshot).
- `approved_at`, `approved_row_version`.
- `approved_consent: "client"` when the queue entry was made through MCP on the client's own tool permission (no form), and `run_authorized_digest` once `task.authorize_run` authorized this exact content. Both are withdrawn with the approval. An approval without `approved_consent` (made before it existed, or by a local script) needs neither.

Material fields: `solar_state.MATERIAL_KEYS`, including `executor`, `local_command` and
`local_timeout` (a different command is a different task). Not material: run counters,
`recurring_last_run`, claims, notification status.

Five keys cover the concurrency contract: `access_policy`, `subtask_policy`, `execution_profile`,
`review_input_digest`, `review_input_manifest`. They are part of the digest only when the task
declares them, so a task without them keeps its `v2:` digest and its approval; the digest version
did not change and nothing needs re-approving. The two policies are validated JSON and are hashed
in canonical form; an invalid one refuses the approval. See `core/docs/execution-reservations.md`.

**Definition** = the body without a first line `# {title}` that equals the stored title, with
leading blank lines and trailing whitespace removed. Renaming rewrites the title and that
heading together, so it does not change the digest.

A task bound to a continuation (see [continuation](continuation-contract.md)) is queued only after its human decision is approved; that decision never replaces content approval or run authorization.

## What the claim does

`task_claim` and `task_claim_next` compare the current digest with `approved_digest` inside the
claim transaction, after block, schedule and recurrence, before `queued -> active`:

- With a snapshot, the body must be the snapshot followed by nothing, or by sections the runtime
  wrote (`## Delivery`, `## Subtask results`, `## Execution Error`, `## Result`). From the first
  such heading on, everything is generated content, headings of its own included.
- Without a snapshot, `definition_body()` removes those sections, each up to the next `## `.
- No digest (`absent`), a digest without the `v2:` prefix (`legacy`) or a different one
  (`mismatch`): the task stays `queued`, the next candidate is tried and
  `approval_digest_mismatch` is written to `audit` (once per task, reason and row version), to the
  log and to the console. Nothing is converted: return it to draft with `task.return_to_draft`, then approve the stored definition with `task.approve`.
  `python3 core/skills/solar-state/scripts/solar_state.py task list-unapproved` lists them.

After the digest gate, the claim applies the risk gate (`needs_run_authorization`): a task with
`approved_consent: client` whose execution is not confined (`run_risk` high: no restricted profile with a
verified implementation for its provider, or not read-only) stays `queued` with the reason
`awaiting_approval` until `run_authorized_digest` equals `approved_digest`. A confined task runs at once.

The stored lifecycle status stays `queued`. Approval responses, task queries and the console display
**Run authorization pending** while authorization is needed. Draft creation and scheduling
warn when the executor will require a second confirmation after content approval. A change to the
approved schedule withdraws both permissions because the schedule is part of the approved content.

A recurring task keeps its authorization for every repeat, and `task.requeue` (error to queued) keeps it too, while the digest does not change. Requeue checks that the stored content approval is still valid before moving the task: an absent, legacy or mismatching approval leaves it in `error` and returns `task_approval_required` with `task.return_to_draft` as the recovery operation. Return it to draft before approving again. If the failure was appended as plain text outside a runtime section, first use `task.update` to restore the intended instructions without that failure text. An authored heading inside the original definition stays part of the instructions. A valid unchanged approval still requeues without withdrawing its execution consent. When `approved_definition` is present, requeue trims `## Execution Error` only from the generated content after that snapshot, then rechecks approval against the resulting body in the same transaction before queueing.

### The wait is visible, bounded and announced

A wait is one approval (its digest and the row version it was made at, so approving the same content again starts a
new wait) at one occurrence (a recurring task's `recurring_last_run`).

- **Visible.** `awaiting_approval`, `waiting_since` and `waiting_expires_at` in the `solar_search` task list and in
  the task detail and status views; reason, `since` and `expires_at` in the console's waiting list.
  `solar approve --pending` lists live run authorization waits and continuation decisions with task IDs,
  deadlines when set, and commands for reviewing each. Listing opens no confirmation and changes no state.
  A recurring task that can be authorized for a later occurrence is listed even before that
  wait has a start time. Once the deadline passes, the CLI omits the expired wait and the
  task query and console label it as expired until the worker processes it. During that
  interval, the query suppresses the suggested authorization operation. These reads
  leave the stored task status, admission checks and worker retirement rules in place.
- **Recorded once.** The first claim that finds the wait writes `awaiting_approval` to `audit` (task, digest,
  occurrence, approval, start, risk; never the instructions). Polling adds nothing.
- **Same start everywhere.** The wait began at the approval (`approved_at`); the record keeps that start, so the views
  and the limit never disagree and a task nobody claimed for longer than the limit ends at its first claim. An
  unreadable stamp is no start. A recurring task's later occurrence has no start until the claim that finds it, so the
  views show no dates before.
- **Bounded.** `SOLAR_APPROVAL_WAIT_HOURS` (default 72; `0` or less turns it off; an unreadable value keeps the
  default) is how long a wait may last. Set it in the environment of the supervisor, the MCP server and the console
  alike: the supervisor applies the limit, the others only show it. Past it the claim ends the wait and writes
  `approval_wait_expired` (also when a person starts the task by name):
  - a one-off task goes back to draft, with its approval withdrawn (`task_approval_withdrawn`, reason
    `approval_wait_expired`);
  - a recurring task skips only that occurrence: `recurring_last_run` is stamped, approval and schedule are kept,
    nothing is owed later, and the next occurrence starts a wait of its own;
  - reading the queue never ends a wait.
- **Announced once.** The supervisor tells the configured chat through `notify_if_configured.sh` (`--waiting`,
  `--expired-draft`, `--expired-skipped`) when a wait begins and when it ends. Title only, never the instructions,
  never the chat a task names, and the task is not touched (`--waiting` also carries the short id and expiry below).
  - The `--waiting` notice adds to the title a short task id (the first 8 characters of the id, longer only if another
    task shares them) and the expiry in local time, computed with the supervisor's `SOLAR_APPROVAL_WAIT_HOURS` (the
    notifier restores it after loading the workspace `.env`). It says "No expiry" only when the limit is off; when the
    wait cannot be read it says "Expiry: not available right now; ask your assistant." Plain text; no instructions,
    paths or buttons. The end-of-wait notices are unchanged.
  - The short id is read-only: `solar_search scope=tasks task_id=<id>` accepts a prefix of 8 or more characters and
    returns the full id and row version when exactly one task starts with it (an exact id wins; several matches are
    refused as `task_ambiguous`). `task.authorize_run` still takes the full id and the version.
  - It runs on its own thread, at most three notices per run, never while draining, so a slow sender never delays a
    claim, the heartbeat or a drain. A sender that hangs is ended after 30 seconds with its whole process group.
  - A notice is taken in `audit` (`approval_notice`) before it is sent and its outcome is recorded
    (`approval_notice_result`). A failure is not retried. A chat that is not configured or not allowed, or a task that
    no longer exists, is recorded as not delivered (`reason: not_configured`), never as sent.
  - A wait that is already over (authorized, edited, cancelled) and an expiry that is no longer true (approved or
    authorized again since) are marked and not announced.
  - A stop that arrives before the send began, before or after the notice was taken, gives it back
    (`approval_notice_released`) for the next supervisor: announcing late beats not announcing.
  - A send already running when the supervisor stops is ended with its process group and recorded as not delivered
    (`reason: supervisor_stopping`); it is not retried, because it may have reached the chat.
  - Notices are read from the last one taken. The cursor is the highest audit row number among the notices of the
    newest day, and the pending ones are the waits and expiries after it, put in row-number order before the batch
    is cut. Both read a window of the audit's own index one row at a time (one day wide, in case the clock went
    back), so the cost does not grow with the audit and a clock that went back never changes which notice comes
    next. Audit rows are written inside serialized transactions, so a row never lands behind a notice taken after
    it and none is skipped. The cursor skips any notice given back, however old the one still taken is. Limits: a clock that went back by more than
    a day, and the lookup of a wait's start (`awaiting_approval` rows of one task), whose cost grows with the number of
    waits recorded, not with the audit.
- **Upgrade.** The wait counts from the approval, so a task already waiting for longer than the limit when this
  version is installed ends at its first claim, with one notice each.
- **Limits.** A recurring task nobody authorizes starts a new wait, and sends a new notice, at each occurrence (about
  once per scheduled occurrence); archive or cancel it to stop them. A task out of its schedule window, blocked by a
  dependency or past a recurring occurrence it already ran can already be past its limit when it first becomes claimable, and a task
  with a schedule window only ends on the first claim pass inside the window after the limit.

## Decisions and limits

- **Title is a label.** Renaming keeps the approval. The title still reaches the provider
  (`Task Title:` in the prompt, and the heading of the body), so a rename can change what the
  provider reads. The rename is a task operation on the client's own permission (no form) and keeps
  `run_authorized_digest` along with the approval. If a stricter rule is wanted, put `title` back in
  `MATERIAL_KEYS`; renames then return the task to draft.
- **Created queued = approved by the creator.** `task_create(status="queued")` stamps the approval
  (explicit queue scripts). Derived children require transactional policy/input validation, their own snapshots and recorded provenance; see `restricted-review-profile.md`. `task_import` does not.
- **Runtime sections.** Text placed under a runtime heading after the first result is not
  protected. `task.update` refuses new instructions that reuse those section names while results
  are recorded, and treats them as an instruction change otherwise.
- **Two snapshots, on purpose.** `approved_definition` belongs to the approval: the digest binds it,
  the claim compares it, and a withdrawn approval removes it. `definition_snapshot` only records
  where the results begin; it is not an approval and survives a withdrawal.
- **Where the results begin.** `definition_snapshot` records the definition the body starts with. It is
  kept when an approval is withdrawn, so results (with headings of their own) stay apart from the
  instructions through any number of edits and approvals. `approved_definition`, bound by the
  digest, is what the claim compares.
- **Edits.** A queued task keeps its approval only when the digest is unchanged (a rename) and the approval is valid; a queued task whose approval is absent, legacy or mismatching goes to draft on any edit. Any
  other edit returns it to draft in the same transaction and withdraws `approved_*`
  (`task_approval_withdrawn` in `audit`). Counters and `recurring_last_run` are kept.

## Readiness and recovery

Task detail/status expose a read-only `readiness` object: content approval state, execution authorization, current row version and `next_operation` (tool plus arguments). Invalid queued approval advertises return-to-draft, not an approval operation that refuses the queued state. Failed tasks with valid content approval advertise `task.requeue` to preserve existing consent; invalid content advertises return-to-draft. Execution authorization is `not_available` outside a valid queued task. Already-satisfied consent opens no new native form (`task_authorization_not_required`). A stale expected version advertises a fresh read. The state readiness query writes no approval or audit row. An MCP pre-confirmation refusal is recorded separately in the gate decision/outcome audit, linked by `trace_id`, without a grant or handler execution.

`task.authorize_run` checks the same readiness before native elicitation and in the final write transaction. A predictable prerequisite failure opens no form and creates no grant. An edit while the form is open still refuses the stale request after acceptance, with structured readiness; preflight never locks a task across a human interaction. A host-approved call without elicitation retains final transactional validation. Active client sessions, caller prose and A3 mandates do not substitute for native execution consent.

`task.return_to_draft` accepts queued or failed tasks. Schema v9 registers `error -> draft` without changing existing task rows or approvals. Recovery preserves body, results/errors, definition boundary, schedule and counters, removes every `APPROVAL_KEYS` field (including `run_authorized_digest`) and records the withdrawal. A failed task never passes through the queue merely to become editable. Approving and authorizing the recovered definition remain separate existing operations; only high-risk work requires the final execution-consent form. Unchanged authorized recurrence/requeue retains existing consent.

Confirmation diagnostics distinguish `accepted`, `declined`, `cancelled`, `timed_out`, `disconnected`, `client_error` and `invalid_response`; `not_accepted` remains a fallback for an unclassified negative callback. Only a correlated accept with a boolean checked approval grants authority. The delayed-response wire test diagnoses protocol behavior, not a fix proven in every client (#101 remains unverified in the real client).

## Ordinary execution context

The executor reads `task_prompt_context` through solar-state under its current claim, after child-result preparation. `current_definition` and the stored boundary determine instructions. `runtime_tail` supplies generated context, explicitly labelled as data without authority. Form summaries use the same canonical definition. A new draft/planned definition, verified through creation/import and run provenance, uses `boundary: definition` and empty generated context without a partial-instructions warning. Missing snapshots on imports remain ambiguous; status alone does not prove a definition is new. Reliable snapshots retain fenced author examples named `## Result`; ambiguous imported boundaries are flagged and retain the whole original content as context rather than dropping material. No historical pruning or token reduction is claimed.

This formatting is not a security boundary or an injection defense. The state approval/risk gates and actual client confinement remain authoritative. Restricted reviews and deterministic local execution keep their existing paths; the digest version and material fields are unchanged.
