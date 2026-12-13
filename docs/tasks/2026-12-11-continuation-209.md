# Task spec: one task with a versioned human-decision wait

**Triage level:** standard
**Date:** 2026-12-11
**Status:** implemented (decision wait and continuity loop); PR review and CI pending

## Objective

Prepare one ordinary one-off draft task and its human-decision wait atomically and idempotently. Approving the exact proposal permits the existing task approval/queue flow; it does not replace execution consent. The first claim consumes the decision permanently.

## Scope

- Additive state schema v10: continuation binding, canonical preparation fingerprint, durable decision receipts and first-claim marker.
- MCP preparation, native-only resolution, exact read-only receipt recovery and passive read surfaces.
- Guards for approval, claims, imports, generic transitions, setters, adoption and execution; independent continuation errors outside review-input recovery.
- A consistent read snapshot binds the native form's displayed action to the validated proposal. It ends before human interaction; unavailable presentation never falls back to a generic form.
- Disposable regression tests, contracts, skill documentation and changelog.
- Asking and answering (same change): optional `question`, Telegram notice, message record (schema v11), reply matching in the gateway, `solar approve continuation.resolve` and `--pending`, `via` in every receipt. See "Asking and answering" in the contract.
- Excluded: signals, planning, business adapters, other notification channels, mandatory coordinator, project hierarchy, real runtime migration and installation. Decisions arriving by reply or terminal never queue, approve or run anything.

## Acceptance criteria

The complete issue body is canonical: [#209](https://github.com/Uhorizon-AI/Solar/issues/209), updated 2026-12-11T09:50:46Z. Body SHA256: `9b829951c32e94a72a492d8342e23942078c8ea46d0b8b5964296f53a52df044`.

| Issue criteria | Coverage |
|---|---|
| 1–3 | One BEGIN IMMEDIATE for task, binding, event and audit; unique occurrence/task keys and FK; closed canonical fingerprint; owner/physical planet identity; fault injection, concurrent retries, completion retries and aliases. |
| 4–6 | Draft preparation; separate business/content/run consent; native provenance only; rejection/dismissal, forged/generic grants and stale payload tests; durable exact receipt lookup without grant replay. |
| 7 | Bidirectional membership; unsupported edits/transitions and invalid queued/active imports refused; persisted corruption blocks queue, claim, adoption and executor. Legacy digest golden retained. |
| 8–10 | Shared named/automatic guards; fresh clock after SQLite write-lock contention and immediately before consumption; resolution/claim/cancel/expiry races; claim/reservation/marker rollback; no renewed admission after release/requeue; supported active adoption; expired drain target cannot starve independent work. |
| 11–12 | Dedicated executor invariant exception; membership validates legacy-shaped active tasks; no review-input reprepare or consent withdrawal; public discovery/native decision/ordinary authorization/both claims/completion tested. Synthetic Router prevents model calls under regression. |
| 13 | Passive condition/reason, exact references, next owner, wait age and opaque attention reference; no notification/inbox adapter. |
| 14–15 | Additive transactional schema migration with backup; prior-code refusal; actual pinned v9 entrypoint validation; updated old-schema fixtures; legacy/children/resources/cancellation/router/client regressions. |

## Checks to run

Use the repository's isolated test runner and disposable workspace/runtime fixtures.

```bash
uv run --project core/tests python -m pytest core/tests/skills/solar-state/test_continuation.py core/tests/skills/solar-mcp/test_continuation_operations.py core/tests/skills/solar-async-tasks/test_continuation_executor.py core/tests/skills/solar-mcp/test_approval_text.py core/tests/skills/solar-mcp/test_confirmation.py -q
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-state /tmp
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-mcp /tmp
python3 core/skills/solar-skill-creator/scripts/package_skill.py core/skills/solar-async-tasks /tmp
git diff --check
```

## References

- Repository policy: `CONTRIBUTING.md`.
- Runtime contract: `core/docs/continuation-contract.md`.
- Canonical issue: #209. Internal origin: SLT-029.
- Inspected base: `16dadb8737af1104acbc29ceee0bc56674e8c9c0`.

## Completion evidence

- State, MCP and async-task suites (`cd core/tests && python -m pytest skills/solar-state skills/solar-mcp skills/solar-async-tasks`) after the review fixes: **2029 passed, 1 skipped**. The continuation files alone (`skills/solar-state/test_continuation.py`, `skills/solar-mcp/test_continuation_operations.py`, `skills/solar-async-tasks/test_continuation_executor.py`, `skills/solar-async-tasks/test_continuation_supervisor.py`) cover concurrent edit/restore presentation, language/checkbox/footer failures, claim contention, rollback and error paths.
- Earlier, wider run (state/MCP/async/router/client-update) before the review fixes: 3059 passed, 2 failed, 4 skipped, 34 subtests passed. The solar-client tests time out under parallel load on a busy machine and pass when run serially; `test_codex_agents.py::test_disabled_by_default_reads_nothing` fails only when the checkout path contains `.codex`.
- One wider failure (`test_locks_stay_in_runtime`) was caused by the harness's inherited explicit runtime override; it passed on both the change and clean base with the runner's normal environment convention.
- The other (`test_finish_cursor_launch_mkdirs_under_the_os_write_guard`) fails identically on the change and clean base with `cursor_state_mkdir_denied`; host validation remains pending. No sandbox configuration was changed.
- Packaging all three modified skills, whitespace checks and client sync passed. Sync used a disposable workspace/runtime, runtime guard, mock launchctl and mock process table.
- Actual pinned v9 read/write entrypoints refused schema v10. Clones without that Git object skip this check unless `SOLAR_REQUIRE_PRIOR_REV=1` requires it.
- Earlier independent reviews found transition/import/setter/presentation and migration-fixture defects. Corrections were applied and tested. The last consistent-presentation snapshot fix still requires independent PR review; prior approvals do not attest it.
- No installation or real runtime migration has occurred. CI and reviews must validate the published PR SHA before integration.

### Review fixes over 69c6f84 (2026-12-12)

- Schema v12 adds delivery state to v11 messages. Reserve the exact question before network I/O, block automatic resend after ambiguous delivery, and report pre-claim retirement across all three read surfaces. Preserve receipts and occurrence keys. Comments are kept whole or refused.
- Focused run: 258 passed including migration from v10 and v11. An initial sandbox run had three executor failures, all passing on rerun with process visibility. A separate disposable five-process contention check produced one reservation and four uncertain results. Reopening after abrupt exit still blocked resend.
- Full pytest run (six workers): 3850 passed, 7 skipped, 74 subtests passed, 4 timeouts in solar-client/test_discovery_profile.py. Serial rerun of that file: 14 passed. No timeout or supervisor test changes.
- State, MCP and async-task packaging, disposable client sync with simulated services and process table, and whitespace checks passed. No live migration or installation. Both [suites](https://github.com/Uhorizon-AI/Solar/actions/runs/49019503705) and both [install checks](https://github.com/Uhorizon-AI/Solar/actions/runs/49019503726) passed on f06ecfc. Release publication was skipped.
- Review history supplied by the maintainer: Cursor approved 69c6f84, Codex requested changes on that revision. Claude (93%), uh-product-tech (94%) and Codex (100%) approved f06ecfc. Those reviews do not cover subsequent changes.

### Follow-up on f06ecfc (2026-12-13)

- Reserve and finish through one path. Parse Telegram JSON, preserve the legacy exit status for ordinary sends, and allow retry only on definite non-delivery. Keep unconfirmed replies out of the router. Expose the decision note and source separately from comments. Reject mixed pending and operation arguments.
- 282 focused tests passed. The first full run exposed an exit-status regression, three client timeouts and a review batch timing failure. The exit status was fixed. The batch timing test passed on rerun and in the final suite.
- Final six-worker run: 3865 passed, 7 skipped, 74 subtests passed and 3 timeouts in solar-client/test_discovery_profile.py. All 14 tests in that file passed in isolation (15.59 s). No timeout thresholds were changed.
- Packaging for state, Telegram, gateway and MCP, disposable client sync, shell syntax and whitespace checks passed. No live Telegram or provider calls.

### Follow-up on f74caf2 (2026-12-13)

- Both [suites](https://github.com/Uhorizon-AI/Solar/actions/runs/49043611916) and [install checks](https://github.com/Uhorizon-AI/Solar/actions/runs/49043611919) passed on f74caf2. The maintainer reported approvals from Claude (94%), uh-product-tech (97%) and Codex (100%) on that revision. Cursor last reviewed 69c6f84.
- Subsequent local changes share the open-question lookup, localize unconfirmed replies and preserve ordinary routing after unrelated inbox errors. A failed rejection write or conflicting HTTP and API status leaves delivery uncertain.
- 307 focused tests passed. Six workers: 3876 passed, 7 skipped, 74 subtests passed and 3 timeouts in solar-client/test_discovery_profile.py. All 14 tests in that file passed separately in 15.16 s. Four skill packages, isolated sync, shell syntax and whitespace checks passed. Live Telegram validation remains pending.

## Limitations

Admission is use-once, not exactly-once business effects. Recovery requires inspecting prior effects, retiring old work and a new authored step_id. Native elicitation is mandatory for MCP resolution. Human chat and terminal decisions remain separate paths. Downgrading code is not data rollback. Later SHA installation needs separate authorization and disposable backup/migration/restart validation first.
