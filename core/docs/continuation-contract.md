# Continuation: one task and a versioned human-decision wait

Issue #209. A planet may need a human decision about one specific proposal before an
already defined next step may run. A continuation records that wait, admits the step once
and leaves task authorization where it was. It is opt-in: tasks without it behave and hash
exactly as before.

A task finishing does not accept a business deliverable, closing an attention item is not
execution consent, and an approved decision is not `task.authorize_run`. Planets keep the
business meaning (deliverables, tickets, priority policy, financial validation, attention).
Solar imposes no project, delivery or ticket hierarchy: tasks are executions.

## Order of events

1. `continuation.prepare` stores ONE ordinary, non-recurring **draft** task and its wait in a
   single transaction. It never queues, approves or runs anything.
2. `continuation.resolve` records `approve` or `reject` for that exact proposal, after the
   client's **native** confirmation. Dismissing the form leaves the wait unchanged; it is not a
   rejection. A decision cannot be revised: to change the proposal, retire the old task and
   prepare a new one with a new `step_id`.
3. Only an approved decision lets the existing `task.approve` queue the task. Run
   authorization (`task.authorize_run`), where the task needs it, stays a separate step.
4. The normal supervisor (automatic claim) or a named claim admits that same task once.

## Asking and answering: the continuity loop

What the wait is for. An asynchronous planet task reaches a point it cannot pass without a person.
It must be able to ask one specific question, end, and have the person's answer find that
question later, with no chat open, so that the work continues from where it stopped. A yes/no
button is one case of that. Free text is the normal case.

1. **Ask.** `continuation.prepare` takes an optional `question` (one short text). Solar stores it
   with the wait and, when a Telegram chat is configured, sends it there as a system notice (the
   same kind as the "waiting for authorization" notice; it only ever goes to the configured chat).
   It says which proposal it is about. Without a chat the wait is still valid and is answered
   through another path. Sending is best-effort and never changes the wait.
2. **Record what was sent.** Every message Solar sends about a wait is stored in
   `continuation_messages` (direction, channel, conversation, Telegram message id, text, and the
   proposal digest, task fingerprint and revision it referred to). The same text is appended to the
   conversation log the router already uses for that chat, so the exchange reads as one conversation.
   `telegram.send` also appends what it sends to that log.
3. **Answer.** A reply that arrives through the gateway (n8n already authenticated the person and
   the gateway checks its shared secret and the allow-listed chat) is matched to a question:
   the message it replies to, or the only open question of that chat. Several open questions and
   no reply target are never guessed: the person is asked to reply to the question's message.
   No open question: the message goes to the router as before.
   - A first word that is a clear yes (`yes`, `si`, `sí`, `approve`, `aprobar`) or a clear no (`no`,
     `reject`, `rechazar`) records that decision and the rest of the text is kept as its comment, but only
     when the message replies to the question's own message. Without a reply target nothing decides (a bare
     "yes" may be meant for the router); the text is kept as a comment and the person is told to reply to the question. Weak words (`ok`, `vale`)
     never decide.
   - The notice shows the object, scope and effect of the proposal, so a yes is not given blind.
   - A reply to a question that is no longer open (decided, expired) is answered as closed and decides nothing.
   - A question whose Telegram message id could not be read is recorded but never matched: the notice result says `sent_unlinked`; decide it by another path.
   - A redelivered message already recorded for the chat is answered as done, never passed on.
   - Anything else is stored as a **comment** on the wait. The wait stays open and Solar says so.
   - The decision uses the proposal digest, fingerprint and revision recorded with the question,
     not the current ones: if the proposal changed since, the answer is refused and the person told.
   - The request key is the Telegram message id, so a retried delivery is idempotent.
4. **Continue.** The planet reads the decision and every comment from `view=continuation`
   (comments carry their channel and time) and prepares the next step. Comments never approve,
   queue or run anything. The optional `decision` block returns `outcome`, `via` and the
   decision's own `comment` from the receipt, separately from standalone comments.
   Missing historical fields are null. A note cannot amend the approved scope.
   If lookup or recording fails, a direct reply, a leading yes/no or a message in
   a chat with a known open question gets a localized `unconfirmed` response. Check
   the receipt before trying again. An ordinary message with no known question
   still goes to the router when the inbox fails.
5. **Three ways to decide, one result.** Each writes the same decision and receipt and
   records how it arrived in `via`: `native_form` (MCP form), `gateway_telegram` (step 3) and
   `operator_cli` (`solar approve continuation.resolve`, which needs a real terminal and your
   typed `yes`; `solar approve --pending` lists undecided waits alongside pending run authorizations and
   cannot be combined with an operation). The MCP operation
   stays native-only for an agent; the gateway needs the n8n secret and an allow-listed chat (the chat, not
   an individual sender, is what it authenticates); and the terminal needs a controlling tty. A tty proves a
   terminal is attached, not that a person is typing: a process allowed to create and drive a pseudo-terminal
   under the same OS user could type `yes`, so the terminal path is trusted local operator access. The residual
   risk is the same as for every other approval secret kept on the machine.
6. **Comments are kept whole or refused.** An answer is at most 2000 characters and a wait keeps at most 50
   comments; beyond that nothing is recorded and the person is told, so `view=continuation` always returns every
   comment in full. The notice is built from one read snapshot of the task and wait, and the binding recorded
   with it is the one that snapshot showed: an answer against a different binding is `stale`.

### Delivery and recovery

Before launching the sender, one short SQLite write transaction checks the live wait,
renders the question and reserves its continuation id and revision in `continuation_messages`.
The reservation includes the destination, exact text, digest and fingerprint. The transaction
ends before network I/O. A concurrent caller cannot send while that attempt is outstanding.
A decision or retirement during delivery cannot be recalled from Telegram. Replies still
require an open wait and a matching binding.

- `sent` with a message id links replies. Repeated preparation reports `already_sent`.
  Success without an id reports `sent_unlinked` and also blocks resending.
- A confirmed launch failure, local sender preflight failure or explicit Telegram rejection
  (matching HTTP and API codes 400, 401, 403, 404 or 429) permits another attempt
  only after `failed` is committed. A failed write reports `uncertain`.
  For linked notices the script reserves exit 80 for definite non-delivery and only reads `result.message_id`
  from a successful JSON response.
- `uncertain` covers an in-flight attempt, interruption, timeout, unclassified sender failure or lost
  local confirmation. It survives restart without a lease or automatic resend. Inspect the
  configured chat and the current proposal, then use the native form or human terminal to
  decide the existing wait. Do not rely on an unlinked chat reply or delete the reservation.
  Audit and conversation logs can be incomplete after a crash. SQLite cannot guarantee
  exactly-once delivery across Telegram.

## Occurrence key and preparation fingerprint

The occurrence key is `(workspace id, physical planet path, work_ref, step_id)`.

- The server derives the workspace id and canonical path from the runtime owner and the
  planet's physical path (realpath aliases share one identity). The caller supplies only the
  planet name, an opaque `work_ref` and the authored `step_id`. The pinned owner workspace
  path is stored and compared as well: a rebind that preserves the workspace id does not
  adopt earlier work. Moving or rebinding a workspace with pending continuations is unsupported.
- `step_id` names the intended step, never a request attempt. Different retry identifiers with
  the same key refer to one occurrence.
- The preparation fingerprint `P` is the SHA-256 of the canonical JSON of the closed shape
  `{version, task: {authored fields in stored spelling, title}, instructions,
  proposal: {ref, digest, claim_before, escalation_ref}}`. The planet is identity, not
  content. Generated ids, timestamps, approval metadata and execution fields are excluded.
- An identical retry returns the original ids and changes nothing, also after the task
  completed. If the waiting draft no longer matches its prepared fingerprint, the retry
  returns `continuation_fingerprint_diverged` instead of success. Error details may include
  the original ids for diagnosis. Retire changed work and prepare a new `step_id`.
  The same key with a different `P` is `continuation_conflict`.
- Tables: `continuations` (`UNIQUE(task_id)`, `UNIQUE(workspace_id, planet_path, work_ref,
  step_id)`, task foreign key) and `continuation_receipts`. Schema v10 is additive and
  backed up; v11 (the question and `continuation_messages`) adds to it. Schema v12 adds delivery state and preserves prior sends, including unlinked ones. Code that speaks an older
  version refuses a newer base, so it cannot claim a pending continuation. Downgrading a SHA is not data rollback: restoring an older backup is a
  separate recovery decision that may discard later writes.

## Binding

The task carries an optional `continuation_policy` (canonical JSON: `version`,
`continuation_id`, `proposal_ref`, `proposal_digest`, optional `claim_before`,
`escalation_ref`; no digest of its own task). It is a material key: absent means the legacy
digest, present-but-empty or null is invalid. The task fingerprint stored in the row is the
material digest of the prepared task and covers the policy.

Membership is checked from both directions. A row still binds its task when the field is
removed, and a field without its row is invalid. Neither half alone makes ordinary work.
Material edits, a changed task kind (recurring, child, review, question, local executor,
subtask policy, state home) or another policy invalidate the binding; reapproval alone cannot
attach changed instructions to an old decision. Public edits that would change the kind are
refused.

Stable reasons: `continuation_waiting`, `continuation_rejected`, `continuation_expired`,
`continuation_recovery_required`, `continuation_row_missing`, `continuation_policy_removed`,
`continuation_policy_invalid`, `continuation_binding_diverged`,
`continuation_fingerprint_diverged`, `continuation_task_kind_changed`,
`continuation_identity_mismatch`, `continuation_not_approved`,
`continuation_first_claim_missing`, `continuation_requires_claim`, `continuation_requires_approval`.
Public setters cannot repoint the policy or change the task into an unsupported kind. Removing a
policy leaves the durable association intact and invalid. Importing queued/active work with an
invalid binding is refused before insertion; generic updates cannot queue or activate a member.

## Decision authority and receipts

`continuation.resolve` is A2 with `client_consent=false` and `native_only`: only a grant the
server issued from an accepted native form for this exact operation and these exact arguments
authorizes it. A generic exact-scope grant, a forged id or caller fields (actor, booleans) do
not. It is not an operator-channel operation and has no generic fallback: without native
elicitation the MCP call is refused. The same decision can be recorded by the person through two other paths
(a reply on the configured chat, `solar approve continuation.resolve`), described under "Asking and answering".

Trust boundary: "native" is a property of the server's own elicitation callback, recorded as a field
of the grant file. Grant files live in a directory the same OS user can write, exactly like every
other Solar approval, so a process running as that user with write access to it could mint one. The
control separates the agent's tool surface from the human's form; it does not defend against code
already running with the user's own file permissions. Binding the grants with a per-runtime secret is
a possible later hardening and is not part of this change.

The form text is built from one consistent, validated read snapshot (closed before the form): the outcome, proposal digest, task fingerprint and
expected revision. Preflight and the final write transaction both check identity, revisions,
binding, a pre-claim task state and the deadline; no transaction is open while a human decides.
If the persisted presentation cannot be read, validated or rendered, no form or grant is issued
(`continuation_confirmation_unavailable` / `continuation_confirmation_mismatch`), with no generic form fallback.

The resolution and its receipt commit together. A receipt is identified by continuation,
request key and canonical payload fingerprint. The recovery route after a lost response is
read-only: `solar_search scope=tasks task_id=<id> view=continuation decision_key=<key>`.
`unconfirmed` means no decision is recorded: a consumed grant is never evidence of a
decision, and a new attempt needs a new explicit confirmation. The same key with another
payload is `continuation_receipt_conflict`; once a decision is committed, new requests are
`continuation_already_resolved`.

## Claim cutoff and use-once admission

Both claim paths (named and automatic) and the queue approval enforce binding, approved
decision, unconsumed occurrence and deadline, and no other path can move a bound task to
`active`. `claim_before` is compared as `now < claim_before` with a clock read inside the
claim transaction immediately before consumption (not at the lock or the start of a scan). It
limits the FIRST CLAIM only, not provider start, adoption or completion. Audit/wait-age timestamps
use seconds; the claim deadline clock and durable first-claim timestamp retain microseconds.

The first claim writes a durable marker in the same transaction as the move to `active`. After
it the decision and admission terms are immutable (receipts stay readable) and no second claim
is admitted: a release to `queued`, an error followed by `task.requeue` or a decision replay
leaves the task `continuation_recovery_required`. Adoption of the SAME admitted execution (a
new token) keeps working; adoption, import and the executor validate both halves of the
membership and the marker, and cannot manufacture a first admission. These failures use
`ContinuationInvariantBroken`, outside the review-input recovery hierarchy: the task is not
reprepared and its approval fields are untouched; it stays non-executable pending explicit
recovery (verify prior effects, retire the task, prepare a new `step_id`). Archiving or
returning the old task to draft does not free the key or reset the marker.

This is an admission constraint, not a promise of revocation before every provider attempt, nor
of exactly-once business effects. A queued task that is expired, consumed or invalid holds no
capacity or drain priority.

## Read surfaces and ownership

`solar_search ... view=continuation` and the `continuation` block of `detail` and `status`
show the condition (`waiting`, `approved`, `rejected`, `expired`, `consumed`,
`recovery_required`, `retired`, `invalid`), a stable reason, the exact proposal and task references, the
next owner and the wait age. A terminal task before first claim is `retired`
(`continuation_retired`, not ready, owned by the planet). Its decision state and receipts
remain historical. Retirement never frees the occurrence or clears a claim. `escalation_ref` is an opaque reference to the planet's attention
item: Solar does not sync, close, migrate or notify it. Without an adapter attention is passive
visibility, and closing or reading an attention item never approves anything.

Out of scope: data signals, adapters, dependency engines, adaptive scheduling, recurring
continuations, per-sender identity (the chat is the boundary: use a private chat), other notification channels, project management.


## Task input waits

An ordinary, approved one-off agent task with Telegram completion or delivery enabled can end a turn by asking for information. The worker asks the responsible agent to emit only `<task_input>{"question":"…","checkpoint":"…"}</task_input>` when it needs a concrete fact or revision instruction. The checkpoint retains working context, draft progress and earlier answers. The notice goes to the task's allowlisted origin chat or the configured default. Follow-up questions and the result use the same chat. Outside a `<delivery>` block, the reserved tag name `task_input` is recognized when followed by a non-word character or the end of the output. Unicode letters and numbers and the underscore are word characters. An attempted declaration must match the exact grammar or the run fails. A completed answer is delivered via the ordinary `<delivery>` mechanism, where quoted tags are content. Local executors, recurring tasks, resource jobs, subtasks, restricted profiles, state homes and proposal-decision continuations retain their existing lifecycles.

The worker parks the same task in the queue and saves the checkpoint in one SQLite transaction. The waiting task is ineligible for either automatic or named claims and the previous reservation drains normally. The existing sender runs outside that transaction. Only an authenticated n8n reply to the linked question message in its own chat can record the answer. The first matching reply closes the question and makes the task eligible for the ordinary supervisor, subject to all existing claim and approval checks. The question and reply require canonical positive decimal Telegram message IDs. The reply ID deduplicates delivery independently of the n8n request cache. Old or retired question messages cannot reopen a task. Messages without a reply target retain their existing routing.

The resumed turn uses the same task instructions and responsible agent, pins the provider used for the question, and receives the question, answer and working context separately from the approved definition. The provider makes a fresh invocation. If it needs more information, it asks what is still missing. On a request to stop, it returns only `<task_cancelled/>` before taking any further action. A reply is input data and records no proposal decision, approval, run authorization or external-send grant. The existing `continuation.prepare` decision wait and its confirmation paths still bind to their own exact task and proposal revision. A revised proposal requires a fresh approval through that workflow.

SQLite schema v13 adds `task_input_questions` without rewriting prior decision receipts. The task detail and status views expose `input_wait` while a question is pending. If delivery cannot be linked to a Telegram message ID, the task remains ineligible and exposes an `unlinked` wait. The runtime cannot safely route a reply before its Telegram message ID is recorded and never automatically resends a possibly delivered question. Operators can cancel the parked task via its normal lifecycle. The host still needs its ordinary gateway and supervisor running. An open IDE is unnecessary.
