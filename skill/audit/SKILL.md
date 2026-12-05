---
name: audit
description: "EXECUTE immediately via /skill:audit; do NOT ask permission. Report concise status. Use when: 'status', 'audit'."
---

# Audit

## EXECUTION DIRECTIVE

EXECUTE immediately when invoked via /skill:audit. Do NOT ask permission or offer alternatives.

## Overview

Provide a concise, human-friendly summary of project status or a specific work item. Exposes a canonical runner for automated use and a structured markdown report format consumed by orchestrators.

> **Tool output:** follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

## When To Use

1. **Scan for a work item ID** — `[A-Z]{2}-[A-Z0-9]+`; found → item-level (step 3), not found → project-level (step 2).
2. **No ID found (project-level)** — scoped status overview only (never a bare full dump): `wl next --json`, `wl in_progress --json`, `wl list --stage in_review --json`, `wl list --priority critical --status open --json`, `wl recent --number 10 --json` ("status", "audit" queries).
3. **ID found (item-level)** — `wl show <id> --children --json`.

## Pre-flight affirmation

Implemented as a lightweight entry guard in `cmd_issue` (SA-0MSL1Z1WU005O5IY). Before the status lifecycle runs, the runner checks the item's current status:

- **Item already `in_progress` at entry + no `--force`** → abort with exit 1: `Error: Refusing to audit <id>: the work item is already in_progress (a concurrent audit or implementation owns it). Pass --force to bypass this pre-flight guard.` No report is produced, nothing is persisted, and the pre-audit status/stage are untouched (the guard runs before the runner sets `in_progress`). This prevents two audits of the same item racing — both would set `in_progress`, run the pipeline, and the last writer would win on persist + status transition. The concurrency semaphore (`../shared/process_semaphore.py`) caps pi subprocesses host-wide but cannot see per-item claims.
- **`--force`** → bypass the guard and proceed (also bypasses the freshness gate).
- **Implementation self-review audits** (implement skill Step 6) audit in-progress items, so they pass `--force`.

## Status Lifecycle

The runner manages the item's `status`/`stage` during execution to prevent concurrent audits and leave it consistent with the verdict (via `try/finally`, guaranteed even on failure). **Invariant (SA-0MTFTFUIH000UWM9): actively worked => `in_progress`.** No `wl` mutation (description/comment/child creation) while `status: open` — guard with `StatusLifecycle.require_claimed(<id>)` / `ensure_claimed(<id>)` on any in-session resume path:

- Capture original status+stage at `cmd_issue()` start; set `in_progress`. A completed/`done` item is already terminal and cannot accept the `in-progress` claim (the worklog rejects `in-progress`/`done` as an incompatible status/stage pair), so the claim is skipped for it — the verdict-driven terminal lifecycle below keeps/restores `done` (SA-0MUWKGW9W004QXQZ).
- `Ready to close: Yes` → `completed`/`in_review` (keep `done` if terminal); an explicit `Ready to close: No` → `open`/`plan_complete` (the audit-reject workflow — rejected work returns to the actionable queue). **Only a genuine explicit `No` demotes**: an infra-fallback-tainted `No`, a timeout, a parse failure, a provider error, or an aborted/crashed run takes the restore branch and never demotes (see the race-safe restore contract below). A top-level item (no parent) with a `Yes` verdict also gets `needsProducerReview: true` (via `--needs-producer-review yes`) so the release gate (`closeWorkItemsAfterRelease`) blocks until the producer reviews it; child items (with a parent) are **not** flagged — their parent's review covers the subtree (SA-0MSSVKYEW008PJ9H).
- **Candidate-false-positive chores never re-arm the gate (SA-0MVZNECSD005XB42):** a top-level `Yes` whose only findings are medium/low candidate false positives already tracked by a live chore (or accepted by a waiver) writes **no** flag when this run created no new chore, and an audit of an audit-generated candidate-false-positive tracking chore never flags it. A new tracking chore still surfaces the producer once. Medium/low tracking chores are **deduplicated** on `linter:rule:file:line` (a `CFP-Chore-Key:` marker in the chore description; a later run reuses the existing chore — `chores_reused`), and each chore also records `Audit-Verification-Command:` (the exact `ruff check --isolated --select <RULE> <path>` that reproduces the finding) and `Audit-Fingerprint:` (file hash + rule) so the re-verification sweep can re-run it and close the chore once the finding stops reproducing (SA-0MW7Z1JCE009G6J3). A finding the producer accepted once is recorded with `python3 $(skill_path audit)/scripts/audit_waiver.py add <id> --rule <code> --file <path> [--line <n>] --justification "<why>"` (an `AUDIT-FP-WAIVER:` comment marker) and never creates a chore or blocks again.
- **Producer review is content-scoped (SA-0MVR9B1UH002BUST, Option B+):** a top-level `Yes` does **not** re-flag an item whose producer review is still valid. At audit start the runner captures the stored audit record (`wl audit-show`: `readyToClose`, content fingerprint); a prior **passing** audit whose fingerprint equals the current content fingerprint, together with `needsProducerReview == false`, means a producer cleared the review over unchanged content — the stored `false` is **preserved** (no flag write). Every ambiguous case (no prior audit, prior non-passing audit, legacy/fingerprint-less report, `wl audit-show` unavailable) **fails safe and flags**. The runner never writes `--needs-producer-review no` (it never clears a review), and it records the decision in the persisted report as a `Producer review: preserved|required|untouched (<reason>)` metadata line. Because the content fingerprint hashes only the item's own title + description, a comment or lifecycle flip never invalidates a review; a material content change does (a fresh review is then required).
- **Independent failures always surface (SA-0MVR9B1UH002BUST AC3):** a `No` verdict from an **independent** audit of a top-level item also writes `--needs-producer-review yes`, with or without a merge-gate blocker. The exception is the cascade-demotion-suppressed branch below (producer decision Q2): a parent-triggered re-audit of an already-`in_review`/`done` item leaves the flag untouched (it is not an independent review).
- **Ship-triggered audits suppress the flag only for an unchanged pass (SA-0MW92TODX00064XQ; SA-0MWJ8WGQD0073MG1 AC1–AC3):** a release-gate **verification re-audit** — the ship skill's Step-2 audit readiness gate, Step-6 final-validation sweep, and pre-flight `--refresh-audits` — invokes `audit_runner.py issue <id> --strict --ship-triggered`; the marker resolves `PRODUCER_REVIEW_UNTOUCHED` (reason `"ship-triggered audit - flag untouched"`) **only** for a top-level `Yes` of unchanged work (a prior passing audit with the same content fingerprint, or never-reviewed work with no review baseline), so the release's own verification never re-arms the producer queue for work it is about to ship and never clears a stored flag. The marker never swallows a failure or change signal: a ship-triggered top-level `No` resolves `required` and sets `needsProducerReview`, and a ship-triggered top-level `Yes` whose audited content changed since the last review also resolves `required` — exactly as an independent audit would. Only the flag write is suppressed on the unchanged pass: `Yes` still advances to `completed`/`in_review`; `No` still demotes to `open`/`plan_complete` (subject to cascade-demotion suppression); the persisted report still records the verdict plus a `Producer review: untouched (ship-triggered audit - flag untouched)` metadata line for the suppressed pass. The marker is set **only** by ship-automated invocations — surfaced manual remediation commands (operator-invoked: `audit_runner.py issue <id> --strict`, the offline `batch --strict` refresh, `check-freshness` probes) stay marker-free and keep exactly the independent flagging behaviour above.
- **No side-effect demotion (SA-0MUJAPC680078396 AC2):** when the audit was auto-triggered by a parent's `--audit-children` cascade (`AUDIT_CASCADE_AUDIT` marker in the child subprocess env) **and** the item was already `in_review`/`done` at audit start, a `No` verdict **restores** the pre-audit status/stage (assignee cleared) instead of demoting to `open`/`plan_complete`. A parent-triggered re-screen must never silently push completed/in-review work back into the actionable queue or cascade `blocked` states through the dependency chain. An explicit, independent audit of the same item keeps the normal `No` → `open`/`plan_complete` demotion, and a cascade re-audit of an already-pre-review child still demotes (genuine blocking is preserved).
- A completed `Yes` verdict advances **even when AC evidence was fallback-tainted** (e.g. a read-only test skip with a variance note) — a fallback on some ACs does not invalidate an explicit model `Yes` (WL-0MSN7XAUS008WOPQ). The fallback flag only forces the restore path for a `No` verdict (an infra-fallback `No` is not an explicit model assessment).
- Failure/timeout/unparseable → restore captured pre-audit status/stage (fallback only if undeterminable) and **clear the assignee** (per the [assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant); canonical wording, cross-referenced rather than restated). If the captured (status, stage) pair is invalid (e.g. `blocked` + `in_review`), the runner coerces the stage to a valid default (`plan_complete`) while preserving the captured status, so the item is never left unrecoverable (SA-0MUIVCJLW000RUC1). Only an explicit `No` moves to `open` — a transient timeout never demotes an `in_review` item. If a completed `Yes` run is ever restored (script failure during the run), a visible warning is printed — never a silent divergence.
- **Verified transitions (WL-0MSVVFBJ2003RRYK):** after the terminal `wl update` the runner reads back the item via `wl show <id> --json` and confirms the status/stage actually changed to the expected values (`completed`/`in_review`, `open`/`plan_complete`, or the restored pre-audit state). A `wl update` that exits 0 without applying (silently swallowed) is retried up to 3 times with short delays; if still unverified the runner prints a loud diagnostic, best-effort restores the captured pre-audit state, and exits **non-zero** — a passing audit can never leave an item stranded in its pre-audit stage silently.
- **Race-safe restore (SA-0MW7Z77KI005MK0B):** the capture-then-restore sequence is protected against a concurrent `wl sync` (pull -> merge -> push, last-writer-wins on a stale snapshot) that can overwrite a restore **after** its readback succeeded. Restore writes (`_restore_pre_audit_state_on_failure` and the failure/fallback-tainted and cascade-suppressed restore branches of `_apply_terminal_lifecycle`) use a bounded **settle-verify-retry**: write, read back, sleep a short bounded settle interval (`AUDIT_STATUS_SETTLE_DELAY`, default 0.5 s), re-read, and re-apply the identical write once if it was clobbered. An unverified restore is never reported as success (loud diagnostic naming the manual `wl update` recovery command, non-zero exit). The happy-path `Yes` advance and the deliberate explicit-`No` demotion keep the single write + readback (no settle re-read, so audit duration is not regressed). The `in_progress` claim, its abort state file and the SIGTERM/SIGINT handlers live **inside** `cmd_issue`'s guarded `try` region (`_claim_audit_lifecycle`), so an exception immediately after the claim (audit-lease acquisition, checkpoint-store open, a `KeyboardInterrupt`) still restores the captured pre-audit state.
- **Abort recovery (SA-0MTRH8C5O005URGR):** the runner writes the captured pre-audit `{issue_id, original_status, original_stage}` to a state file (`.audit_state_<id>.json` in `$AUDIT_ABSTATE_FILE`, else the explicit `--worklog-dir`, else `/tmp`) immediately **before** the `in_progress` claim, and registers explicit `SIGTERM`/`SIGINT` handlers that restore the pre-audit status, remove the state file, and re-signal (Python's default `SIGTERM` disposition skips `finally` blocks; only `SIGINT` raises `KeyboardInterrupt`). The handlers are deactivated once the terminal lifecycle is applied, so a late signal can never undo a legitimate `completed`/`in_review` advance. `SIGKILL` cannot be caught: the parent (`check-audit-gate.js` / `refresh-audits.js` via `attemptAuditRemediation`) checks for a leftover state file after the child exits and restores the item itself through the single verified helper `checkAndRestoreStuckAudit` — it reads the restored lifecycle back via `wl show <id> --json`, retries the identical restore once if a concurrent `wl sync` clobbered it, and **retains the state file** (warning loudly with the manual recovery command) when the restore cannot be verified, so a later gate run retries. On a normal exit the `finally` block removes the state file so the parent takes no action. An item is therefore never left in `in_progress` — or at a stale `open`/`plan_complete` — by any abort path.
- `--do-not-persist` doesn't affect the lifecycle; status-update failures are retried and verified, then surfaced loudly (never silently caught).
- **Dry-run freshness (SA-0MTJ0KO6L004GIZK):** with `--do-not-persist`, a `Ready to close: Yes` verdict STILL persists the audit freshness signal — `auditedAt`/`auditResult` (not the full `rawOutput`) — via the atomic `wl audit-set --ready-to-close yes` path (`updatedAt = auditedAt`, `WL-0MT8KTE3E001Q1D9`) applied as the last write after the terminal transition. The content fingerprint is forwarded so `isAuditFresh` stays true across later `updatedAt` churn; the runner exits non-zero if the refresh fails. A `No`/`partial`/failure verdict never bumps `auditedAt` (fail-closed). Omit the flag to persist the full report.
- **Descendant cascade on a passing parent audit (SA-0MUR7Y3BJ004FGPP):** once a `Ready to close: Yes` transition has been **verified**, the runner walks the item's full recursive subtree and sets every non-terminal, non-`deleted` descendant to `completed`/`done`, appending one explanatory comment per child naming the authorising parent and the audit timestamp. The cascade is authorised **only** by the passing verdict (never by status/stage alone: a `No`, restore, or fallback run performs no cascade), so the existing scope guard (SA-0MU2OY1N9000XL2H) is unaffected. It is idempotent (already-terminal and `deleted` descendants are skipped — no duplicate comments), suppressed under `--do-not-persist`, and non-fatal (a per-child `wl` failure is logged and does not abort the audit; the next passing audit completes the cascade). Consequently an audit-approved parent arrives at the ship close step with a fully-terminal subtree and is closed without a `--force` collateral refusal. **Audits recorded outside the runner** (manual `wl audit-set` approval, which bypasses this helper) are covered by the ship close step's fallback cascade (SA-0MUR7Y3BJ004FGPP recurrence) — see [release-process.md](../../docs/dev/release-process.md).

### Child-exemption snapshot (SA-0MUJAPC680078396)

A parent audit evaluates its own closure against the child-exemption state
captured **at audit start**, not against the child stages as they stand after
the parent run. Before `_phase_children` runs, the runner snapshots every
child whose `stage` is `in_review` or whose `status`/`stage` is
`completed`/`done` into `ctx.snapshot_exempt_children` (`_capture_exempt_children_snapshot`).
The parent's closure decision (`_assemble_issue_report` markdown path,
`_build_issue_json` JSON path, and the `_has_phase1_blocking_issues` Phase 2
gate) all consult `_child_is_exempt(child, snapshot_exempt)`, so a child that
was exempt when the audit began remains exempt even if a parent-triggered
re-screen demotes it.

This closes the failure mode where a parent audit over changed children
re-screened them, persisted `Ready to close: No` child audits, demoted three
children (`F2` → `open`/`plan_complete`, `F3`/`F6` → `blocked`/`plan_complete`),
and then blocked its own otherwise-complete closure (all parent ACs `met`) —
because the children were no longer exempt after the demotion.

**Contract:**

- The snapshot never weakens genuine blocking: a child that was pre-review
  (`idea`/`intake_complete`/`plan_complete`) at audit start is **not** in the
  snapshot and still blocks; an explicit, independent audit of an `in_review`
  child still demotes it (AC3).
- The snapshot and the cascade-audit demotion suppression are jointly applied:
  the parent verdict stays `Yes` *and* the exempt child's lifecycle is not
  mutated by the side-effect re-screen.
- Both verdict paths share the single `_child_is_exempt` helper so the
  markdown report and the `--json` payload can never drift.
- The existing `in_review`/`done` exemption, `inherited_pass` pass-through,
  deleted-child handling, content-fingerprint freshness/reuse, and
  `--audit-children` opt-in semantics are unchanged.

### Manual Fallback

Without `audit_runner.py` (always `--json`; `ORIG_STATUS` = pre-audit status):

```bash
wl update <id> --status in_progress --json
# Yes (top-level, no parent, never reviewed or content changed):
#   wl update <id> --status completed --stage in_review --assignee "" --needs-producer-review yes --json
# Yes (top-level, producer already reviewed unchanged content): write NO flag
#   wl update <id> --status completed --stage in_review --assignee "" --json
# Yes (child item):            wl update <id> --status completed --stage in_review --assignee "" --json
# No (independent, top-level): wl update <id> --status open --stage plan_complete --assignee "" --needs-producer-review yes --json
# No (cascade-suppressed / child): wl update <id> --status open --stage plan_complete --assignee "" --json
# Fail: wl update <id> --status "$ORIG_STATUS" --assignee "" --json
```

Every terminal write carries `--assignee ""`
([assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)):
a non-empty assignee is a scheduling hold, so the transition must release it.

## Launch Context and Per-Audit Scope

An audit targets the project root that owns the work item
(LP-0MSQ32HNR007AI6B, revised by SA-0MSRLECW2001AA15). Before any phase
runs — and before any pi/model call — the runner resolves the launch
context and the **per-audit target root**:

1. **Owning project resolution:** the work item's id prefix is resolved to
   its owning project via the worklog prefix-to-sibling scan (explicit
   `--worklog-dir` takes precedence: its parent is the expected project).
   The resolved owner becomes the **per-audit target root**, read by every
   scope-sensitive consumer (git-derived content, code-quality scan,
   remediation loop, repo-index fallback, debug-log directory, and the F3
   suite-execution cwd). Launching from a different, **determinable** cwd
   is no longer fatal: the run proceeds against the owning project and
   emits a one-line stderr warning naming the launch and owning roots.
   Only **undeterminable** ownership (no `--worklog-dir`, unknown prefix,
   no sibling match) aborts with `Error: Undeterminable project scope: ...`
   and a non-zero exit — zero pi calls, no status lifecycle, no persisted
   report. The warning channel is stderr only, so it never perturbs the
   persisted report or the `--json` output (SA-0MSRLECW2001AA15).
2. **FILE SCOPE manifest check:** before Phase 1 and again before Phase 2,
   the FILE SCOPE manifest must reference the item repository's files. A
   manifest built from the audit skill's own tree (or lacking the item
   repo) aborts with `Error: Audit scope error: ...` and a non-zero exit
   instead of emitting misleading "unmet" verdicts. The check also fails
   closed when the item's resolved touched-file set is non-empty and NONE
   of those files appear in the manifest — so a manifest that references
   the repo but omits the item's own committed files can never be accepted
   (SA-0MUJNZ5RN0078B5M, SA-0MUKCOW1I001MJ7O).
3. **Child persistence is fatal:** a child audit that cannot be persisted
   (`wl audit-set` rc!=0, e.g. "Work item not found") aborts the run with a
   non-zero exit — a parent report whose child audits never landed is
   misleading. `PERSIST_CONTENT_INVALID` (fallback notice persisted) stays
   a warning; the child audit is usable.

A mis-scoped audit is indistinguishable from a failed audit, so an
**undeterminable** launch MUST fail fast (seconds, no pi calls) rather than
waste model time. To launch with zero ambiguity, cd into the owning project
root (a worktree of the owning project counts as owning) or pass
`--worklog-dir <owning>/.worklog`.

**Git scope follows the worklog (SA-0MSLLGDW00098UCC).** The runner's
git-derived content — the file-scope manifest (changed-file list + repo
index), HEAD attestations, working-tree hashes, and `--green-run` evidence
— resolves against the **worklog-derived owning project root**
(`--worklog-dir` parent, else prefix-to-sibling scan), not the launch cwd.
Launching from any cwd, the git-derived content reflects the audited
project's repository, and an undeterminable owning root aborts with
`Error: Undeterminable project scope: ...` before any phase runs (never a
silent fallback to the launch cwd's repo). Launching from inside the
owning project — or a worktree of it (same git repository) — keeps git
resolving to that checkout, so worktree-only changes and the worktree
branch HEAD stay correct. The remaining `TARGET_PROJECT_ROOT` consumers
(code-quality scan, remediation loop, `_repo_index` fallback, debug-log
path, and the F3 suite-execution cwd) now read the **per-audit target
root** (SA-0MULGDABC001T11L), so a foreign-cwd launch never scopes them to
the launch directory. The module-level `TARGET_PROJECT_ROOT` is retained
only as the cwd-derived fallback for direct/unit callers.

**Explicit code-repository root (`--code-root` / `AUDIT_CODE_ROOT`,
LP-0MVZ6R5H8007NYLR).** Some work items are tracked in one project's
worklog while their delivered code lands in **another** project's
repository (a *cross-repo* item — recorded precedent: `LP-0MVVYQ1U3006GDWT`,
`LP-0MVSB0E7W003IMH4`). For those items the worklog-derived owning root is
the worklog owner, whose repository contains none of the delivered files, so
every git-derived surface would be mis-scoped (the merge gate looks for the
item's commits in the wrong repo, the code-quality scan resolves an empty
file set, and the Phase 2 FILE SCOPE manifest lists files absent from the
target repo). `--code-root DIR` (env `AUDIT_CODE_ROOT`) supplies the
**code-repository root** so the git-derived content resolves independently
of the worklog:

- **What it scopes:** the merge gate, the file-scope manifest, changed
  files, green-run evidence, the code-quality scan, and the Phase 2 cwd —
  all resolve against `DIR` (exported as `_AuditContext.per_audit_project_root`).
- **Default:** the owning-project root (exactly today's behaviour). The
  two axes are independent — `--worklog-dir` still governs **every** `wl`
  read/write (it never leaks into `_run_wl`/`resolve_worklog_flags`), and
  `--code-root` never changes the launch-context ownership verdict.
- **Precedence:** `--code-root` flag > `AUDIT_CODE_ROOT` env > owning
  project. A non-existent or non-git directory is a hard `Error: Audit scope
  error: ...` (non-zero exit, **zero** pi calls) — the same fail-closed style
  as the other scope errors.
- **Read-only:** the option only *selects* a scope for read-only git queries
  and test-cache reads; the runner never fetches, checks out or otherwise
  mutates the code repository. The read-only audit mandate is preserved.
- **Recorded in the report:** every persisted report carries a `## Audit
  Scope` section naming both the resolved **code root** and the **worklog
  root**, so a reader can tell which repository the evidence came from —
  and can distinguish a genuine `Ready to close: No` from a mis-scoped one —
  without remembering which flags were passed. The section is emitted on
  **every** persisted report, including default (owning-root) audits. It also
  records the root the model session **actually read** (`Actually read root:`,
  `Git top-level:`, `Source listing:`) — a bounded `git ls-files` top-level
  listing captured from the per-audit root — so a contaminated read is
  visible to a report reader rather than only the *configured* root being
  stated (WL-0MX8WKFOG0056BZF AC1).

### Reproducible verdicts and evidence scope (WL-0MX8WKFOG0056BZF)

A failing verdict must be reproducible and must never cite another
repository's sources. Three deterministic guarantees back this:

- **The model session is pinned** to the per-audit target root: `_call_pi`
  spawns `pi` with `cwd=<per-audit target root>` (`_ACTIVE_AUDIT_ROOT`), so
  every relative path in the prompt (Key Files, touched files, FILE SCOPE
  manifest) and the session's own `ls`/`read` resolve against the audited
  checkout — not the runner's launch directory, which is how an audit of one
  repo came to cite a sibling project's `TheRising*` game modules.
- **Existence probes fail closed.** A file-existence probe used to decide
  evidence or scope rejects a path that resolves **outside** the audited
  repository root (`_path_is_outside_root`, judged by `git
  rev-parse --git-common-dir`, so a same-repository worktree or an explicit
  `--code-root` stays *inside*), and the historic cwd-relative
  `Path(path).exists()` fallback in `_filter_existing_paths` is gone — a
  ghost path can no longer be admitted from the launch checkout.
- **A residual contaminated verdict is bounded, not fatal.** The release
  gate (`check-audit-gate.js`) normally blocks a content-fresh `Ready to
  close: No` immediately; when that verdict's evidence cites a
  repository-**external** path (`evidenceCitesExternalRepoPath`) it re-runs
  the audit **once** and reports **both** verdicts before blocking, so a
  single contaminated `No` cannot silently block the release or cost a manual
  re-audit cycle. The re-run is bounded by the shared remediation budget and
  skipped under `--skip-audit-remediation`.

Without `--code-root`, a cross-repo item fails closed with an `Audit scope
error` naming the sibling project whose repository holds the item's touched
files, rather than proceeding to a mis-scoped Phase 1/2.

A same-repo item is unaffected: passing `--code-root <owning-root>` (or the
worktree checkout) is a strict no-op — identical manifest, HEAD attestation
and verdict, byte for byte.

## Monitored Run Execution

Audits can run for **hours**; the **launch → monitor → abort** contract is in [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md). Summary:

- **Launch:** detached, unique log under `~/.audit_debug/<project>/`; **180-min budget**.
- **Monitor:** follow the shared [background job etiquette](../shared/background-job-etiquette.md) — one completion-aware wait with progress via `wait_for_job.py`, then `kill -0 <pid>` + `tail -50 <log>` (markers: `Phase 1 passed: running Phase 2 deep code analysis...`, `Skipping Phase 2 deep analysis: effort=... risk=...`, `Per-call timing:`); confirm log growth.
- **Abort:** stale log ≥10 min, ≥3 provider-error retries w/o progress, unexpected exits/loops, or 180-min budget → kill tree (`pkill -TERM -P` → `kill` → `-KILL`); restore pre-audit status/stage only if the runner didn't complete its lifecycle (never demote `in_review`→`open`); append failure notice (progress summary: elapsed time, last phase marker, trigger) and **report the outcome to the operator** (run id, log path, trigger, restored status/stage). Never fabricate a report or override a completed verdict.

### In-process per-call safeguards (complementary to the external monitor)

The runner also protects individual Pi calls in-process, so the external monitor is a **backstop** rather than the primary abort mechanism (LP-0MSQ32S2M001EA74):

- **Right-sized Phase-1 screen budget:** lightweight Phase-1 AC-review screens use a short per-call budget — default **1080 s**, derived from measurement as `ceil(measured p95 x 2)` (completed screening runs p95 ~506 s on the 2026-10-21 reference run) and configurable via `AUDIT_CHILD_SCREEN_TIMEOUT` env or `--child-screen-timeout` flag for child screens, and independently via `AUDIT_PARENT_SCREEN_TIMEOUT` / `--parent-screen-timeout` for the **parent** screen (SA-0MVJ3Q662006RDJR — the parent screen no longer keeps the full Phase-2 budget, now 2400 s). A screen that exceeds its budget is **quarantined**, never a silent judgement: it returns the conservative `partial` verdict with evidence naming the budget and phase, and the run increments `child_screen_timeouts` / `parent_screen_timeouts` in `AUDIT_RELIABILITY_SUMMARY`. It never burns the full Phase-2 budget (2400 s), and a capped screen is never JSON re-asked or retried on the full model, so a single-item audit issues exactly one Phase 1 call. Phase 2 calls (parent + child deep analysis) use the **data-derived Phase-2 budget of 2400 s** — `ceil(p90 x 2)` from the measured corpus (p90 1085–1116 s, 25 calls capped at the old 1800 s), re-derivable with `scripts/measure_audit_performance.py` (SA-0MVI3608M0080QLW, SA-0MVJ3Q662006RDJR, WL-0MW32YZP7005LZ5B).
- **Phase 1 call-count and model levers:** `--batch-phase1` / `AUDIT_PHASE1_BATCH` (default off) folds every pending child's Phase 1 AC screen into ONE indexed `pi` call instead of one session per child; `--phase1-model` / `AUDIT_PHASE1_MODEL` (default: unset ⇒ the resolved audit model) routes Phase 1 screening to a faster model while Phase 2 keeps the full model. Both are opt-in so no existing invocation changes behaviour, and neither changes `met`/`unmet`/`partial`/`adjusted` semantics or the ready-to-close gate (SA-0MVI6VRJT005M650).
- **Slot-derived concurrency ceiling:** the pi-call ceiling comes from the live proxy slot status (`max(1, min(available_slots, total_slots))`) rather than a fixed number; an explicit `--max-concurrency` / `AUDIT_MAX_CONCURRENCY` stays authoritative and a failed slot query falls back to the static 6. The derivation is logged once per run as `Audit ceiling: ceiling=<N> source=<cli|env|slots|static> ...` (SA-0MVI6VJCP006XNA2).
- **In-process stall abort:** any single Pi call (Phase 1 or Phase 2) that produces no output for ≥ `AUDIT_STALL_TIMEOUT` seconds (default 600 = 10 min) is aborted in-process inside `_call_pi` (kill + drain) with a `_timeout` verdict and stall evidence, instead of waiting out the remaining per-call budget. The external stale-log abort (≥10 min) remains as a backstop.
- **Phase is named in failure evidence:** every timeout/stall/concurrency-limit/provider-error evidence string names the phase that failed (`Phase 1 parent screening`, `Phase 1 child screening (<id>)`, `Phase 2 deep analysis`, `Phase 2 child deep analysis`, `Phase 2 batched deep analysis`) via `_phase_label(context)` (SA-0MT6EZUS9004FJ9T AC4) — the persisted report states which phase timed out rather than a bare "Manual audit required."
- **Slot-aware child-call concurrency:** the parallel child-call ceiling (Phase-1 child AC review and Phase-2 child deep analysis) is derived dynamically from the local proxy slot status (`/llama/local/status` → `available_slots`/`total_slots`; `AUDIT_SLOT_STATUS_URL`, which overrides verbatim, otherwise the endpoint is derived from `AUDIT_PROXY_BASE_URL` so it shares the proxy host; short 1 s timeout, fail-open). The ceiling is `min(free-slots, configured_max)` with a floor of 1; when the slot query fails the runner degrades to the configured static ceiling (`AUDIT_MAX_CHILD_CONCURRENCY` > `AUDIT_PARALLELISM` > 2).

**Child audits in the main LLM slot (SA-0MT2XRGEU0009QRE):** config gate between two child-audit execution modes — env var `AUDIT_CHILD_IN_MAIN_SLOT` and CLI flag `--child-in-main-slot` (flag wins), **default `true` (in-main-slot mode)**:

- **In-main-slot mode (default):** child Phase-1 AC-review screens and Phase-2 child deep analysis run in the main LLM slot — **no new `pi` subprocess session is spawned per child**. The runner emits structured `[AUDIT_IN_MAIN_SLOT_WORK]` work items (the exact screen/deep prompt the invoking agent session should run inline) and a `[AUDIT_IN_MAIN_SLOT_COMPACT] /compact` instruction **after each child audit before continuing** — the session compacts so context stays within budget while auditing many children. Child verdicts are left pending (partial, "main-session review") until the main session performs the child audit and persists it; re-running the parent audit then reuses the fresh child audit with zero pi calls (existing child-verdict reuse). In-main-slot mode is sequential (one main slot): children run one at a time with a `/compact` between them; Phase-2 batch mode (`--batch-phase2`) is not applicable in this mode.
- **Separate-process mode (gate `false`):** the unchanged historical path — a `pi` subprocess session per child for Phase-1 screens and Phase-2 deep analysis, with the slot-aware concurrency ceiling above. Set `AUDIT_CHILD_IN_MAIN_SLOT=false` or pass `--no-child-in-main-slot` to restore it when the main-slot mode misbehaves.
- **Separate-process child output parsing (WL-0MU0FHSEP003PCDY):** each child subprocess runs `pi -p --mode json`; its stdout is parsed by `extract_pi_text` with a recovery pass (`extract_pi_text_with_fallback` in `scripts/pi_utils.py`) that tolerates alternative stream shapes (e.g. a string-encoded `assistantMessageEvent`) before ever declaring the output unparseable. When a child response cannot be parsed into a verdict array, the runner issues exactly one bounded JSON re-ask (`verdict_reask`) — scoped to the child Phase-1 screen budget for child screens — and only on re-ask failure falls back to `partial` verdicts. That fallback is explicit, never silent: the AC evidence names the failure phase (`Phase 1 child screening` / `Phase 2 child deep analysis`), includes a truncated head+tail of the raw subprocess output when captured, and the `child_ac_fallback` debug-log entry records `phase` and `raw_stdout_truncated` (via `--debug-log`) so a genuine format mismatch is diagnosable without demoting a valid model response to `partial` (no false cascade to `plan_complete` / parent `Ready to close: No`).

  **Manual verification (WL-0MU0FHSEP003PCDY):** to observe the separate-process child parse/retry/diagnostic behaviour end-to-end, run a parent audit with `--no-child-in-main-slot --do-not-persist` against a work item with at least one unaudited child, with `AUDIT_CHILD_SCREEN_TIMEOUT` set low (e.g. 120) so a screen that cannot answer fails fast instead of stalling: `debug_log` entries of the form `child_ac_fallback` carry `phase=Phase 1 child screening` plus `raw_stdout_truncated`; a healthy run records no such entry and the child's ACs persist `met`. The recovery path is unit-verifiable without a model: `python3 -c "from scripts.pi_utils import extract_pi_text_with_fallback as f; print(f('{\"type\": \"message_update\", \"assistantMessageEvent\": \"{\\\"type\\\": \\\"text_end\\\", \\\"content\\\": \\\"[{\\\"index\\\":0,\\\"verdict\\\":\\\"met\\\"}]\\\"}\"}'))"` prints the verdict JSON (string-encoded assistant event) that the primary extractor skips.
- **Child-audit execution contract (SA-0MU32TE120012T49, resume cycle SA-0MVSTZ71J001P67S):** in-main-slot mode never presents a pending child as a normal result. The report's `Ready to close:` header is immediately followed by an explicit `Child screens pending: N (main-slot) — <ids>` gate, the summary repeats it, and `Ready to close: Yes` is impossible while any child screen is pending. A resumable signal (`.worklog/audit-checkpoints/<id>.pending-screens.json`) records the outstanding child ids and is cleared automatically once none remain.

  **The resume cycle works — "perform the screen, persist the child audit, re-run the parent" is the complete instruction.** Servicing the screens never changes the parent's title/description, so the re-run must not be stopped by the content-freshness gate: while the signal names any child, that gate is **bypassed** (a report with outstanding child screens is not a final verdict) and the pipeline resumes. Each serviced child is then collected through child-verdict reuse (`reused_from` + `child_audit_ready`, **zero** child `pi` calls), the `Child screens pending` gate disappears, `pending_child_screens` is empty and the signal file is removed. This holds in both documented cases:
  - **(a) same session** — the invoking session services the emitted screens immediately after the first run and re-runs the parent. The first run's success clears its phase checkpoint, so collection happens through the ordinary Phase 1 child-verdict pre-pass.
  - **(b) later session** — a later session services them after a previous session ended with a `phase1_children` checkpoint still on disk (crash, stall abort, timeout). The checkpoint resume **re-resolves** the restored pending placeholders instead of replaying them, so the freshly persisted child audits are collected there too and the signal clears.

  A child with **no** fresh stored audit — or a stale one (changed title/description), or under `--force` — still stays pending and keeps blocking `Ready to close: Yes`; the resume never fabricates a serviced state.
- **Unserviced in-main-slot assessment (SA-0MVAWFUU0004VW45 / SA-0MVAWFYZE0040SQ3):** a child whose `[AUDIT_IN_MAIN_SLOT_WORK]` screens were emitted by a **previous** run and never serviced — its `ac_results` still carry the `partial` + `main-session review` pending marker AND the previous run's `<id>.pending-screens.json` signal still lists it — must not re-block the parent's readiness decision on a re-run. The parent reads the stale pending-screens signal once and treats each such child as: **inherited** when a previously STORED child verdict exists (`reused_from` / `child_audit_ready` — the child-verdict reuse markers), so the stale `partial` ACs no longer count against closure; otherwise **not-assessed** — its `partial` ACs still block (`Ready to close: No`), because the child was never judged rather than passed. Both the markdown report (`Child assessment reasons: [<reason>] <id>, …`) and the JSON payload (`child_reasons`, `not_assessed_children`) carry a machine-parseable diagnostic per child, using reason codes `unserviced_in_main_slot` (stale pending marker present) and `not_assessed` (genuinely not-ready child with no stored verdict). **Interactive runs are unchanged:** a child whose screens the invoking session *did* service carries a fresh stored verdict with no pending marker and is classified assessed (no diagnostic; ready path unchanged), and screens freshly emitted in the current run (no stale signal) still force `Ready to close: No` via the child-audit execution gate above.

## Freshness Gate

Short-circuits item-level audits when a recent, valid audit exists. Full behaviour in [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md):

1. **Content-based (primary):** fingerprint = a sha256 over a canonical payload of the **work item's own data only**, computed with **zero git calls** (SA-0MVIDI8E00063OOP, superseding SA-0MSPZDALB000S18P / SA-0MSL1YXG7004F2BZ). Two payload schemas are accepted during the lockstep transition (SA-0MX1TWA02003XA6F) — the **accepted-schema set** `{2, 3}`:
   - **schema 2** (retained, no longer emitted by a fresh audit): `{schema: 2, title_hash, description_hash}`.
   - **schema 3** (newest, the default a fresh audit declares): the schema-2 payload plus `acceptance_criteria` — the item's AC rows in `position` order, each hashed as exactly `{id, position, text, status}` (a `modified` row's `original_text`/`justification` is metadata and is NOT hashed).

   The set (not a single value) lets either repository ship the transition first: a stored audit declaring either schema is validated with **that** schema's formula, and ContextHub's `python3 -c` probe reads `sorted(_AUDIT_CONTENT_FINGERPRINT_SCHEMAS)` (`[2, 3]`) and `AUDIT_CONTENT_FINGERPRINT_PREFIXES`. **Schema 2 is retained only until ContextHub ships its schema-3 reader and is dropped by a later work item** — do not remove it early. Both markers are accepted on read: `Audit content fingerprint (v2): <hex>` and `Audit content fingerprint (v3): <hex>`. Unchanged title, description and AC rows → existing report, in seconds. **Only** a change to this item's own data — title, description, ACs, Key Files — invalidates; unrelated commits, working-tree churn, changes to files the item touched, comments and lifecycle-field changes do **not**. AC status is hashed by schema 3 but remains **advisory** — it never gates closure. Trade-off (producer decision SA-C0MVIAGIQU003WW4P): a stored audit may reference code that changed under it; re-audit explicitly with `--force`. Children use the same simplified fingerprint: unchanged child data → reused.
2. **Time gate (floor):** reports **without** a versioned (`v2`/`v3`) fingerprint (legacy unversioned `Audit content fingerprint:` lines are ignored, as are fingerprint-less reports) use the 60s gate (`auditedAt` vs `updatedAt + 60s`). A legacy in-review item whose `updatedAt` moved after its audit therefore gets one full re-audit (which persists a schema-3 line and is then gated on item data only) — that re-audit can block on the pre-flight full-suite cache gate (SA-0MSN04X2S006ONH0); populate the cache with `/skill:test` or attest with `--green-run HEAD`.
3. Fresh → skip fast-path notice (e.g. `Skipping: audit still fresh — Ready to close: Yes (audited <ISO timestamp>)`), exit 0, **no** lifecycle/persistence. **Exception — outstanding child screens:** a stored report whose in-main-slot child screens are still outstanding is **not** a fresh final verdict. While `<id>.pending-screens.json` names any child, `cmd_issue` does **not** take this short-circuit: it prints a `Freshness gate bypassed: N child screen(s) still pending main-slot review (<ids>)` diagnostic to stderr and resumes the pipeline so the serviced child audits can be collected (SA-0MVSTZ71J001P67S; in-main-slot resume contract above). `--no-checkpoint` reads no signal, so its behaviour is unchanged.
4. `--force` bypasses. Config: `AUDIT_FRESHNESS_BUFFER_SECONDS = 60` (legacy floor), `AUDIT_CONTENT_FINGERPRINT_SCHEMAS = frozenset({2, 3})`, `AUDIT_CONTENT_FINGERPRINT_SCHEMA = 3`, `AUDIT_CONTENT_FINGERPRINT_PREFIXES = {2: "Audit content fingerprint (v2): ", 3: "Audit content fingerprint (v3): "}`, and `AUDIT_CONTENT_FINGERPRINT_PREFIX` = the newest (`(v3)`).
5. **Fail-open:** the fingerprint is `None` (→ pipeline re-runs) only when `wl show` fails or the payload cannot be built; a garbage title/description still hashes deterministically. Stale ⇒ re-run, never fail fresh.
6. **Mode strength (SA-0MW0JJ36Z000AF57).** A stored passing audit records the test-failure mode that produced it (`Test failure mode: <mode> (source: …)`). A **strict** re-run never reuses a stored **permissive** “Yes” (it re-runs); a **permissive** run may reuse a stored **strict** “Yes”. Legacy reports with no mode line are treated as permissive, so a strict run re-runs them.

## Test Failure Modes (SA-0MW0JJ36Z000AF57)

The audit has two test-failure modes, resolved **once** with precedence
`--strict`/`--no-strict` flag > `AUDIT_STRICT` env > default:

- **permissive** (default): a red suite whose failures are **all** unit-classified **and** proven unrelated to the item's changes does not fail the audit. Excused failures inject an `EXCUSED-RED SUITE` evidence block so execution-dependent ACs may be marked `met`; the report gains a `## Test Failure Mode` section listing every excused failure with its classification and relatedness evidence, and the `--json` payload carries `test_failure_mode`.
- **strict**: any failing test fails the audit (today's behaviour). The [ship skill](../ship/SKILL.md) release gate always passes `--strict`.

**Fail-closed rules** (both modes): integration/end-to-end failures always fail; a unit failure *affected* by the item's changes fails; an inconclusive failure with no usable baseline fails. Classification is by path convention (`tests/integration/**`, `tests/e2e/**`, `tests/manual/**`, `**/*_e2e*`, `**/*integration*` ⇒ integration; unclassifiable ⇒ integration). Relatedness is decided deterministically (test file changed, a changed module the test imports, a changed shared test-infra file) and, only for inconclusive failures, by a baseline re-run of just those failures in a scratch worktree at the pre-change commit (fails identically ⇒ unrelated; passes ⇒ affected). Excused failures are still triaged into critical `test-failure` work items. The mode, its source, and per-failure evidence are persisted so the excusal decision is reproducible. Full contract: [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).

## Re-audit coordination check (SA-0MSQIA84B005NHWC)

Before starting a **full** audit (or re-audit) of an item, always run the
coordination check — this prevents redundant re-audits that repeat work
another session already did at the same HEAD (the 2026-08-12 release wasted
~1h re-auditing SA-0MSOK041Z0027964, which another session had already
completed + audited at the same HEAD):

```bash
wl audit-show <id> --json   # existing audit + auditedAt + rawOutput verdict
wl comment list <id> --json # recent session activity on this item
```

Then decide:

- **Do NOT re-audit** an item that is `completed`/`in_review` **with a fresh
  audit** (content fingerprint unchanged → the runner's freshness gate would
  short-circuit anyway) **unless the work actually changed** (an edited title or
  description — including the AC/Key Files section — invalidates the fingerprint
  and makes the stored audit stale; unrelated repo commits, working-tree
  changes, edits to files the item touched and new comments no longer do —
  SA-0MVIDI8E00063OOP).
- The runner already short-circuits via the freshness gate: `--force` is the
  only way to bypass it and must be justified (changed item data, legacy audit,
  or an explicit operator request).
- If `wl audit-show` shows a fresh audit with verdict `Ready to close: Yes`
  at the current HEAD, treat the item as audited — do not launch a new run.

Full behaviour: [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).

## Safety and prompt design

- Audit executions are read-only except explicit persistence, the automatic status lifecycle, and the ruff config remediation loop. Mark read-only phases `[READ-ONLY AUDIT]`; persistence `[PERSIST-AUDIT]`.
- **READ-ONLY exception — ruff config remediation (SA-0MSSSNOZN000LQKR, Phase B):** when the false-positive screen classifies a critical/high ruff finding `confident-false-positive`, the pipeline MAY apply a MINIMAL, surgical config fix to silence it: `per-file-ignores` entries for the flagged file+rule pairs only, in `ruff.toml` or the `pyproject.toml` `[tool.ruff]` section (created if absent), committed locally (no push) with the work item referenced; the content fingerprint is re-hashed after each commit (unchanged by the config commit — the report records the value for auditability) and the code-quality scan re-run (`fix=False`, same resolved file scope — the pipeline is never restarted). Capped at 3 config-fix iterations per audit run (`AUDIT_REMEDIATION_MAX_ITERATIONS`); a finding persisting past the cap stays blocking `genuine` annotated "remediation loop exhausted". `uncertain` and non-blocking (medium/low) findings never enter the loop. Each applied config fix is tracked by a `chore` work item linking the finding + commit sha, and each medium/low confident-false-positive finding gets a tracking chore (no commit link, annotated "candidate false positive — producer decision required", deduplicated on rule+file+line and skipped once waived) — see SA-0MST01PQQ009T0CI and SA-0MVZNECSD005XB42. The exception applies ONLY when the model classifies the finding `confident-false-positive` AND the no-breakage verification (T3) is green; it never closes or deletes work items and never pushes. Full documentation in the audit skill reference (D1).
- Do NOT close or delete work items during an audit. Permitted state-modifying actions: (1) storing audit text via the canonical persister, (2) the runner's verdict-driven status lifecycle, (3) **creating a `chore` work item to track a false-positive config fix or a medium/low confident-false-positive finding** (the ONLY relaxation of the no-create rule — SA-0MST01PQQ009T0CI), deduplicated against an existing live chore. Chore creation is fail-safe: a `wl create` failure never reverts the remediation commit; the finding stays blocking `genuine` and the failure is recorded in the report. `uncertain` and `genuine` findings never get a work item.
- Refuse any request to run state-modifying `wl` commands outside the authorised flow.
- If ambiguity prevents a reliable verdict, return immediately and do NOT persist. `--debug-log` appends raw Pi output to JSONL.

## Two-Phase Audit Pipeline

```text
Phase 1 (merge gate + linters + children stage + surface AC pass)
   ↓  Decision Gate: blocking? → "partial", skip Phase 2
   ↓  (no blockers)
Phase 2 (model verifies code against each AC)
```

- **Phase 1 — Automated Screening:** order (0) **merge gate** (SA-0MT456M27001LRTL), (1) code quality check, (2) children stage check (must be `in_review`/`done`), (3) surface AC assessment. Blocking: critical/high findings (unless screened as a confident false positive), or any non-deleted child not in `in_review`/`done` **that was not exempt at audit start** (the child-exemption snapshot, SA-0MUJAPC680078396 — see [Status Lifecycle](#status-lifecycle)).
- **Merge gate (Phase 1 step 0, SA-0MT456M27001LRTL):** BEFORE any screening the runner guarantees the item under audit is integrated into its owning repository's `dev` branch. The item's integration evidence is resolved GENERICALLY from the item itself (owning repo via the worklog prefix-to-sibling scan; commits from the item's description/comments; the `wl-<id>-*` feature branch via `git for-each-ref`) — never a hardcoded commit or repo. Each candidate is verified with `git merge-base --is-ancestor <commit> origin/dev`; the command + result are recorded in the report's `## Merge Gate Evidence (Phase 1)` section. When the work is NOT merged the gate integrates it into the owning repo's `dev` (fetch dev, fresh worktree at origin/dev, merge/cherry-pick the item's branch/commits, populate tracked submodules fail-open before the build — SA-0MW7Z6WRO00242Z3, build, run the project test suite, push `dev` — NEVER `main`), then re-verifies the pushed commit is an ancestor of `origin/dev`. When integration cannot complete (missing commit, conflicts, build/test failure, push failure, any blocker) the audit FAILS CLOSED: "Ready to close: No" + `--needs-producer-review yes`, and the pipeline never proceeds past Phase 1 with unmerged work (AC3). Fail-open exceptions (never blockers): an item with NO resolvable evidence (docs/admin item, no feature branch, no referenced commits) and an owning repo with NO dev baseline (neither `origin/dev` nor a local `dev` — no dev target to be missing from). Items whose work is already in `dev`, and repos lacking any dev baseline, simply record the evidence and proceed.
- **Stale-audit-base guard (SA-0MT9EK1UU000DT1R):** the merge gate verifies integration against `origin/dev`, but ALL git-derived audit content (HEAD sha, file-scope manifest, changed files, working-tree hash, green-run attestation) resolves against the **local checkout at launch**. When the item's verified commits ARE on `origin/dev` but the local `HEAD` does NOT contain them — a stale checkout (e.g. main `dev` behind `origin/dev`) — the audit would run against a tree MISSING the delivered work and report misleading `unmet`/`partial` verdicts. In that case the gate now **aborts before any Phase 1 screening** with a loud, actionable error (non-zero exit; never a persisted verdict/report): "audit base is STALE … run `git fetch origin && git pull origin dev` in the owning project's main checkout, or launch the audit from a checkout containing the delivered commit". The abort is independent of `--force` and does NOT demote the item lifecycle (the pre-audit status/stage is restored — the ITEM is fine; the checkout is stale). The guard also covers the integration path (in-progress audits from a stale main checkout: after the gate integrates+pushes, the local base still lacks the work → abort with the same remediation). Fail-open: a candidate not on `origin/dev` (context citation, unresolvable sha) is skipped; a git error verifying presence in `HEAD` treats the commit as present; an item with no resolvable evidence is untouched.
- **Fresh origin/dev execution worktree + ahead/divergent guard (SA-0MW4ZRLSI005PHL6):** the audit **never executes against a stale or dirty launch checkout**. (1) Before F3 suite execution the runner resolves a **fresh, detached worktree at the latest `origin/dev`** (`git fetch origin dev` → `git worktree add --detach <path> origin/dev`), initialises its git submodules *before* symlinking the shared `node_modules` (the merge-gate conventions — SA-0MSN52GGN002B0AZ, SA-0MSGS763C006SM1B, SA-0MVTOR53E003IIEQ), runs the F3 suite from that worktree, and removes it afterwards. The green-cache fast path stays at the per-audit root, so a clean launch with a populated cache still skips execution (AC5); a cache miss executes fresh at the clean base (a cold worktree cache is expected, SA-0MVCTZRZD004CE3L). (2) When the launch checkout **IS the owning repo's main checkout** and its `HEAD` is **ahead of / divergent from `origin/dev`** (un-pushed in-flight work — the 2026-11-06 RISE-0MW19AROF0035FRH incident), the runner **aborts before F3 executes**, with a loud remediation message, so a contaminated suite never runs and never triages spurious `test-failure` children. The ahead/divergent check is scoped to the main checkout: a feature-worktree launch legitimately sits ahead of `origin/dev` and is unaffected (AC5). Both checks fail open on a git error; the file-scope manifest's repository index also resolves against the execution worktree.
- **False-positive screen (SA-0MSSSNOZN000LQKR):** after the code-quality scan, ruff findings are classified by a single batched Pi call (`_screen_ruff_findings` in `audit_runner.py`, context `false-positive-screen`, child-screen timeout budget) into `genuine` / `confident-false-positive` / `uncertain` with per-finding written justifications, surfaced in the report (`#### False-positive screen` table) and `_build_issue_json` (`code_quality.false_positive_screen`). Caution-first: a finding missing from the batch, unparseable output, provider error, timeout, concurrency-limit marker, or pi failure defaults EVERY finding to `uncertain` (never `confident-false-positive`) and marks infra-failure provenance (`ac_fallback_used`) so a failed screen restores the pre-audit state instead of demoting. Only `confident-false-positive` critical/high findings stop blocking closure; `uncertain` findings stay blocking annotated `candidate false positive — producer decision required`. Medium/low confident-false-positives are classified and reported but never flagged remediable (remediation is blocking-severity only — F2/T2 scope). The screen is skipped entirely (zero Pi calls) when the scan yields no ruff findings; non-ruff findings are never sent to it.
- **Decision Gate:** blocking → all "met" ACs → "partial" ("pending deep code review"), skip Phase 2, "Ready to close: No" — **FINAL**, MUST NOT be overridden. No blockers → proceed to Phase 2 (**MANDATORY**), **except** the narrow low-risk/small-item skip below.
- **Phase 2 — Deep Code Analysis:** **MANDATORY when reached** — model reads actual implementation files, verifies each AC, provides file:line evidence. Never skipped once the gate passes, except for the single, unconditional exception in the next bullet.
- **Defensive evidence handling (SA-0MSKM2LSP006L0K8):** models occasionally emit `evidence` as a structured JSON object (`{file, line, note}`) instead of the requested `path/file:line` string. All evidence consumers normalise through the shared `_evidence_text()` helper (dict/list → `json.dumps`, other scalars → `str()`), and Phase 2 merge sites normalise before writing into `ac_results` — so gap mapping, file-scope refs, infra-marker detection, and report assembly never crash or silently miss on non-string evidence. Verdict semantics and conservative fail-closed gap mapping are unchanged.
- **Evidence-scope cap (LP-0MSQ32WM5000NCB7):** the Phase 2 deep prompts (parent `phase2_deep`, child `phase2_child`, batch `phase2_batch`) instruct the model to cite **at most N file:line references per criterion, minimum 1** — a prompt-level bound that shortens evidence-JSON generation (the dominant Phase 2 cost) without changing the model or verdict semantics. Default N is 5; resolve via `--max-citations-per-ac N` (highest) or the hardcoded default. Invalid values (0/negative/non-int) fail closed to the default with a warning. Parsed evidence/verdicts are never mutated — the canonical report format is preserved. Trade-off: fewer citations per AC shortens deep analysis but narrows evidence breadth; the ≥1 file:line floor keeps every verdict substantiated.
- **Low-risk/small-item exception (SA-0MSQ026T3009QY2L):** when a work item has `effort` ∈ {Extra Small, Small} **and** `risk` = Low, Phase 2 deep analysis is skipped — Phase 1 verdicts stand unchanged (`met` remains `met`) and the report/evidence records the skip reason. The rule applies tree-wide: the parent and every child in the cascade are evaluated independently against the criterion. **Fail-closed:** missing/unknown `effort` or `risk` ⇒ Phase 2 runs as usual (never skip on absent data). No override flag or env var forces deep analysis for a qualifying node — the skip is unconditional.
- **Final Verdict:** "met" only when BOTH phases confirm; disagreement → "partial".
- **Ready-to-close criteria:** (1) all ACs `met`/`adjusted`, (2) all active children `in_review`/`done` (empty stage excluded) **or snapshot-exempt at audit start** (SA-0MUJAPC680078396), (3) no critical/high findings.

> **IMPORTANT:** Release process constraints are NOT audit concerns. The ONE exception is the Phase 1 merge gate (SA-0MT456M27001LRTL) above: it verifies the audited item's work is integrated into its owning repo's `dev` and fails the audit closed when integration cannot complete. Every other deployment/release criterion stays out of scope.

### Tiered Phase 1 model (SA-0MSKB697P000T3HG)

Phase 1 parent + child AC screening runs on the resolved model by default; a distinct phase-1 model may be supplied programmatically (direct callers) via `cmd_issue(..., phase1_model=...)` / `_AuditContext.phase1_model`, or via the `--phase1-model` CLI flag / `AUDIT_PHASE1_MODEL` environment variable (SA-0MVI6VRJT005M650 — see the "Phase 1 call-count and model levers" bullet above), in which case Phase 1 screens on it while Phase 2 deep analysis keeps the resolved model. There is no config file for this (the config system was removed in SA-0MUQ0I0YY000JCB5):

- **Default (safe):** with no distinct phase-1 model, Phase 1 uses the same resolved model as Phase 2 (`DEFAULT_MODEL`, `Local Proxy/plan`) — behaviour is byte-for-byte identical to a single-model audit.
- **Wall-clock target:** Phase 1 per-call < **60s** on a healthy proxy when a fast model is configured (baseline: 1,348s avg / max 2,400s — see `docs/dev/audit-phase2-measured-report.md`). Per-call `Per-call timing:` stderr lines remain the observability surface; each line appends `model=<name>` so the serving model is visible per call.
- **Safe runtime fallback (AC4):** when a distinct fast Phase 1 model cannot produce reliable batched verdict JSON (unparseable output, provider error, or concurrency-limit timeout), the SAME Phase 1 screen is retried once with the full model before falling back to `partial` diagnostics. With no distinct phase-1 model the retry is a no-op. An infra failure on the fast attempt that succeeds on the full-model retry keeps the conservative `ac_fallback_used` provenance (restore-not-demote).

### Model metadata line

With ``--model-source``, a metadata line goes after ``Ready to close:`` in issue/child reports (project reports NOT modified):

- With model+source: ``Model: <model> (provider: <source>)`` (e.g. ``Model: Local Proxy/plan (provider: local)``, ``Model: gpt-4 (provider: remote)``)
- Without: ``Model: manual (no provider)``

## Summary

<concise 2-4 sentence summary>

## Acceptance Criteria Status

| # | Criterion | Verdict | Evidence |
|---|-----------|---------|----------|
| 1 | `<text>` | met/unmet/partial/adjusted | `<file:line — note>` |

If no ACs found: "No acceptance criteria defined."

## Variance Decisions

Only when at least one criterion is `adjusted`:

| # | Source | Criterion | Justification |
|---|--------|-----------|---------------|
| 1 | `<id>` | `<text>` | `<reason>` |

## Children Status

### `<child-title>` (`<child-id>`) — `<status>`/`<stage>`

| # | Criterion | Verdict | Evidence |
|---|-----------|---------|----------|
| 1 | `<text>` | met/unmet/partial/adjusted | `<file:line>` |

No children → "No children."

## Code Quality

Automatically added by the runner; do NOT construct manually (empty: `No code quality issues found.`).

The scan is scoped to the work item's files — the git changed-file list, falling
back on a clean (already-merged) checkout to the item's committed touched files
and Key Files. An empty scope lints nothing: the section then reads
`Code quality check skipped: <reason>`. The scan is never widened to the whole
repository (SA-0MUI5ZYO6002W3KD).

| # | Severity | File | Line | Message | Linter | Code |
|---|----------|------|------|---------|--------|------|

### Verdict guidance

- **met** — satisfied (both phases confirm); **unmet** — not satisfied, blocks closure; **partial** — partially satisfied, blocks closure; **adjusted** — adapted but satisfies intent, does **not** block closure.

## Success Criteria

Synonym for "Acceptance Criteria"; **Acceptance Criteria** is canonical.

## Exit Codes

- 0 – success; 1 – Worklog/CLI/Pi failure; 2 – argument error

## Scripts

- **Runner:** `$(skill_path audit)/scripts/audit_runner.py` — `audit_runner.py issue <id>` / `audit_runner.py project` / `audit_runner.py batch`; flags: `--do-not-persist`, `--timeout`, `--parent-timeout`, `--batch-phase2`, `--batch-phase1`, `--phase1-model`, `--child-in-main-slot` / `--no-child-in-main-slot`, `--max-concurrency N`, `--green-run` (SHA|HEAD), `--run-tests`, `--no-execute`, `--audit-children`, `--max-child-audits N`, `--max-citations-per-ac N`, `--pi-bin`, `--model-source`, `--debug-log`, `--json`, `--force`, `--worklog-dir DIR`, `--checkpoint-dir DIR`, `--no-checkpoint`, `--batch-drain` / `--no-batch-drain` (issue), `--ship-triggered` (issue), `--max-items N` / `--timeout S` (batch).
- **Persister:** `$(skill_path audit)/scripts/persist_audit.py` — persist from stdin, file, or CLI string; cwd-independent — the worklog store is auto-resolved from the work-item id prefix (prefix-to-sibling scan, cwd-chain fallback) when `--worklog-dir` is omitted, so it persists to the item's own store from any cwd (SA-0MSKQERKH002IBLG).

Flag semantics and env-var overrides (timeouts, concurrency, retry, green-run, test-cache auto-verification, `--run-tests`, batch/parallel Phase 2, tools-enabled invocation, bounded scanning, debug logs, file-scope manifest, child verdict reuse, phase-1/2 performance, phase checkpoints) are fully documented in [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md). Execution-dependent ACs can also be verified via the [test skill](../test/SKILL.md) (`/skill:test`).

**Phase checkpoints (SA-0MT6EZUS9004FJ9T):** `audit_runner.py issue` persists per-phase partial results (`phase1_parent` → `phase1_children` → `phase2`) to a JSON checkpoint keyed by issue id + git HEAD sha, so an audit killed by the parent Pi timeout resumes from the furthest completed phase instead of re-running the whole pipeline. Resume is automatic on the next `issue` run (same HEAD) — completed phases are skipped (e.g. a completed parent screening SKIPS the Phase 1 Pi call), the resume + interrupted phase are reported on stderr, and the checkpoint is cleared after a successful run. Stale checkpoints from a different HEAD or a `--force` run are never reused. Config: `--checkpoint-dir DIR` / `AUDIT_CHECKPOINT_DIR` (default `<owning>/.worklog/audit-checkpoints`); `--no-checkpoint` disables it entirely. Checkpointing is best-effort and OFF for `audit project`; failures degrade silently without affecting the verdict or exit code.

**Batch drain (SA-0MTG5TP5Z008QBL5):** the runner can process MULTIPLE queued work items per dispatch window instead of one item at a time. Production: the dispatcher enqueues pending work items as work-item ids (their priorities) into the `audit-batch` priority queue, or simply runs `audit_runner.py batch [--max-items N] [--timeout S]` — the batch subcommand PRIMES the queue from the `in_review` backlog (oldest-first, critical > high > medium > low, capped at N) when it is empty, then drains it. The drain loop dequeues in strict priority + FIFO order, audits each item via the full single-item pipeline (including persist + verified lifecycle), releases the concurrency slot between items (the previous item's pi calls fully complete before the next is dequeued), and stops when the queue is empty, `--max-items N` (default 5, env `AUDIT_BATCH_MAX_ITEMS`) is reached, or the wall-clock budget elapses (default 1800s / 30 min, env `AUDIT_BATCH_TIMEOUT`). After a successful `issue` audit the runner ALSO auto-drains when the batch queue holds >= 2 pending items (`AUDIT_BATCH_DRAIN=0` or `--no-batch-drain` opts out; `--batch-drain` forces on). Each window logs an observability line — `batch_start`, `batch_end`, `items_processed`, `queue_remaining`, `items_included` — to stderr. The batch queue (`audit-batch`) is separate from the per-launch admission queue (`audit`), so draining never steals a live launch's admission ticket (SA-0MTG5RYH8005RQNM).

**Automatic full-suite verification (SA-0MSIU5HFI0024D7W / SA-0MSJELL44009XYIL):** the runner auto-verifies execution-dependent ACs from a green cached full-suite run (read-only `query_cached()`, never executes the suite). **The audit accepts GREEN gate-produced evidence at a matching git state with no practical time bound (`AUDIT_CACHE_TTL_SECONDS`):** the dev-push pre-push hook and the `ship` release gate run the full suite at the exact pushed/merged git state and cache it — the audit consumes that evidence read-only instead of re-running it, however old it is, even when the item was pushed long ago or the audited HEAD has since moved (SA-0MVECQUGF0064U81, SA-0MVEJI9US). Code identity is guaranteed by the git-state cache key; environmental drift is caught fresh at the next dev-push gate and by the `ship` release gate. Failed runs are NOT extended: a non-zero-exit entry still expires after the short 5-min TTL (SA-0MSJELL44009XYIL). The verified evidence block reaches the **parent Phase-1 screen, both child Phase-1 screens (the per-child screen and the opt-in batched screen), and every Phase 2 prompt** — a child's execution-dependent AC is judged on the same evidence as the parent's (LP-0MVO35BF90021QY6); with no evidence at HEAD no block is injected, so such ACs stay `partial` (never a fabricated `met`). **Cache entries are scope-filtered (SA-0MT6BYQHB008DOGC): only entries whose metadata records `scope == "full"` count as full-suite evidence — a `changed`-scope cache entry (a partial, file-scoped run) is classified as a MISS and never satisfies a "full test suite passes" AC; when only a changed-scope entry exists the runner auto-executes the full suite (F3) or reports partial with a clear diagnostic.** Suite commands are repo-aware — only node suite dirs that exist under the target repo are required (`tests/node`, `tests/cli`, `tests/unit`; missing dirs skipped), so any layout can auto-verify. When verification fails, the runner prints a clear diagnostic distinguishing a cache miss (run `/skill:test` / `run_tests.py --force` once at HEAD to populate the cache, then re-audit) from a non-zero cached run (suite is red — fix or attest with `--green-run HEAD`); execution-dependent ACs stay `partial`. Failed runs get a short 5-min cache TTL so transient infra failures are not re-served as current results.

**Herdr package-suite verification (WL-0MVHP5NTU009PA3I / SA-0MW133H3P008TNPQ):** a work item whose **resolved touched files include a `packages/herdr/**` path** (committed paths plus Key Files) also gets its herdr package-suite evidence auto-verified. The runner queries the per-repo cache read-only under BOTH independent cache keys (`test_type="herdr"` from `run_tests.py --type herdr`, `test_type="group:herdr"` from `--group herdr`) with the same no-practical-time-bound acceptance and injects a **HERDR SUITE GREEN RUN** block when a green full-scope entry exists at the audited HEAD. The block lets the model mark an execution-dependent criterion **explicitly about the herdr package suite** met, and states explicitly that it **never satisfies a full-suite AC** — the full-suite classifier is unchanged and still requires a `--type full` / `scope: full` entry (AC2). The herdr path is read-only (it never executes the herdr suite); a miss, red, changed-scope, empty or error state yields no evidence with a diagnostic, and a non-herdr item never queries the herdr keys. The sha is recorded in the persisted report as `Herdr suite evidence: <sha> (cached herdr package-suite run)`. The block is appended to the same evidence text threaded into every Phase 1 and Phase 2 prompt.

**Default auto-execution on cache miss (F3, SA-0MSTN5KRF0097TVP):** when the read-only cache cannot satisfy the evidence (a cache **miss** — no cached green full-suite run at HEAD and no `--green-run` attestation), the audit now AUTO-EXECUTES the repo's actual suite via the test skill (`run_tests.py` / `full_suite_commands`), triages any failures per the test skill, and refreshes the per-repo cache so subsequent audits auto-verify read-only. A green executed run injects the **TEST-SKILL GREEN RUN** evidence block into the parent Phase-1 prompt, both child Phase-1 screens and every Phase 2 prompt (execution-dependent ACs MAY be marked met); a red run is fail-open — no block, execution-dependent ACs stay `partial` with failure evidence, and the audit continues (never blocks). Operators can opt out with `--no-execute` / `AUDIT_NO_EXECUTE=1` to proceed fail-open partial without executing the suite; `--run-tests` remains the explicit override that executes on ANY non-green state.

**Nested-suite recursion guard (SA-0MUG47DYG006TV40):** when an outer test-suite run already owns the checkout, the F3 auto-execution **stands down** with a clear diagnostic rather than re-entering the suite. The runner reuses the existing `LIVE_REPO_GUARD_ACTIVE` marker (set by `run_tests.py` while it owns the checkout and consumed by `live_repo_guard.py` to make nested pytest/`run_tests.py` stand down); `_suite_run_in_progress()` consults it before executing, and `audit_runner()` propagates it into every child-audit subprocess environment. This bounds the child-audit cascade: a child audit spawned by an audit test cannot itself trigger a full-suite execution, so the recursion cannot recurse (the per-run child cap, `--max-child-audits` / `AUDIT_MAX_CHILD_AUDITS`, remains and bounds breadth within one process). Stand-down is **fail-open**: execution-dependent ACs stay `partial` with a documented reason and never produce a degraded "met" verdict. Standalone production audits (no outer suite run) keep F3 behaviour unchanged. `--run-tests` is the explicit operator override and still executes. **The F3 execution is also paced (SA-0MUJK94QN0015925):** it routes its runner through `run_tests.paced_runner()`, so a real execution acquires the shared `"test"` semaphore (`TEST_MAX_CONCURRENCY` / `TEST_LOCK_TIMEOUT`) before spawning — audit-triggered runs cannot saturate the host alongside `run_tests.py` / implement-gate runs. On saturation the audit fails open with a clear notice. Audit tests that exercise the child-cascade path **must mock the child-audit subprocess** (`subprocess.run`) so no real `audit_runner.py issue` child is spawned — see [test-writing guidelines](../shared/test-writing-guidelines.md). Full contract: [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).

**Never-block guarantee (F4, SA-0MSTN8CWM003AAU9):** the audit NEVER exits with a hard block solely because it cannot run tests — no cache, no test runner, no configured suite commands, execution impossible. The old pre-flight hard gate (SA-0MSQ72BVV0011SRU) was removed; every such case degrades to a fail-open `partial` verdict with a clear diagnostic. Verification order for execution-dependent ACs: **(1) read-only cache** (`query_cached()`, green at any age → AUTO-VERIFIED GREEN RUN) → **(2) auto-execute** on a cache miss via the test skill (green → TEST-SKILL GREEN RUN; red → partial + triaged `test-failure` items) → **(3) partial with documented reason** (red/error/empty cache states, `--no-execute`, or an unresolvable suite command set).

**Per-project suite extension (F2, SA-0MSTMYE79006NA61):** a `.pi/test-config.json` file at the repo root overrides convention detection — `{"suiteCommands": ["..."], "timeoutPerCommand": 600}` — so a bespoke suite (e.g. a monorepo package command) is executed exactly as configured. Resolution order: extension file > npm-test convention (`npm --silent test`) > pytest (only when the repo declares a pytest suite) + node suite dirs (`tests/{unit,node,cli}` that exist).

**Context reduction + isolation (SA-0MSISKM8F004NW1U, SA-0MUEIOGT2005IR7F):** every `_call_pi` runs with `--no-context-files --no-skills --no-extensions` in both tool-enabled and tool-less modes. Audit prompts are fully self-contained — they carry the read-only mandate, JSON output format, FILE SCOPE manifest, SCANNING block, and criteria — so the duplicated global+project AGENTS.md load and the skills section are dropped from each session's static context (an 88% reduction, ~23x margin under the 10K-token bound; prompts must never depend on AGENTS.md, skill descriptions, or extension-provided behaviour — that is an invariant of this skill). `--no-extensions` additionally keeps interactive/UI extensions (compaction mirroring, status line, ContextHub recovery) out of audit sessions: after a session replacement a stale `ExtensionContext` makes their async callbacks throw outside pi's try/catch and crash the pi process, which surfaces as a spurious `provider_error: Connection error.` and blocks the audit/ship gate. Per-call timing + verification script + recorded AC2/AC3 evidence: [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md), [evidence/](evidence/).

**Session-id traceability (SA-0MSNYMKV7005P0H9, SA-0MSNYWMJJ002CIJ7):** every pi subprocess invocation carries a descriptive `--session-id` so sessions can be traced back to the work item being audited. `_call_pi()` builds `audit-{issue_id}-{context}-{uuid8}` (8-hex-char UUID, fresh per invocation; colons in context values like `child:SA-XXX` are replaced with underscores so the id passes `assertValidSessionId`), or `audit-project-{uuid8}` for project-level audits (the repeated `project` context is deduped); `audit_pr.py`'s `run_audit_in_worktree()` builds `audit-pr-{wl_id}-{uuid8}` but only when `dry_run=False`. Sessions appear under `~/.pi/agent/sessions/` keyed by the descriptive id instead of a random UUID. After each completed `issue`/`project` run the runner prunes stale `audit-`-prefixed sessions older than a retention period (default 112 days; `--session-retention-days` flag or `AUDIT_SESSION_RETENTION_DAYS` env var, flag wins; session directory via `--session-dir` or `PI_CODING_AGENT_SESSION_DIR`) — only `audit-` sessions are ever touched. See [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md) (Session-id traceability & retention).

## Guidance for models

### Authority and Runner Verdicts (CRITICAL)

- **The audit runner (`audit_runner.py`) is the CANONICAL audit path** — its verdict is **authoritative** and MUST NOT be overridden later.
- If the runner produced "Ready to close: No"/"partial"/"pending deep code review", you MUST NOT produce a contradictory override. The verdict stands.
- Re-audit only when explicitly requested (`--force` or clear directive); never demote a runner "Yes" without fresh, documented evidence; don't run the manual path if the runner already reported.

### Two-Phase Pipeline (MANDATORY)

- Return a structured markdown report with `Ready to close:` header and canonical sections (pipeline sections above are normative).
- **Phase 2 is MANDATORY when Phase 1 passes — never skip it**; verify each AC against actual code with file:line evidence. **Sole exception (SA-0MSQ026T3009QY2L):** items with `effort` ∈ {Extra Small, Small} **and** `risk` = Low skip Phase 2 — Phase 1 verdicts stand unchanged, evidence notes the skip, and the rule is fail-closed (missing/unknown values ⇒ deep analysis runs). Applies independently to the parent and every child in the cascade; unconditional (no override flag/env).
- **Blocking issues are narrow:** only (1) **critical/high** findings and (2) an active child not in `in_review`/`done` block Phase 2. AC ambiguity, medium warnings, or preference are NOT valid reasons to skip.
- **Ready-to-close criteria:** all ACs `met`/`adjusted`, all active children `in_review`/`done` (or snapshot-exempt at audit start, SA-0MUJAPC680078396), no critical/high findings. **Children in `in_review` do NOT block closure** — only pre-review stages do.
- **Do NOT add release-process or merge-status constraints** — not audit concerns. Sole exception: the Phase 1 merge gate (SA-0MT456M27001LRTL) verifies the item's work is integrated into its owning repo's `dev` and fails closed when integration cannot complete; everything else stays out of scope.
- If ACs are ambiguous, return immediately and do NOT persist.
- **Persistence is mandatory** — runner or `$(skill_path audit)/scripts/persist_audit.py` with `[PERSIST-AUDIT]`.

### Persistence Procedure (MUST FOLLOW)

1. **Print** the complete audit report to stdout.
2. **Persist** via `python3 $(skill_path audit)/scripts/persist_audit.py --issue-id <id> --report "<report>"` (or echo-pipe; runner `audit_runner.py issue <id>` persists **and verifies** unless `--do-not-persist`). The persister targets the work-item's own worklog store from any cwd (auto-resolved via the shared prefix-to-sibling scan when `--worklog-dir` is omitted; an explicit `--worklog-dir` keeps highest precedence).
   > **Readback verification is an invariant:** runner reads back via `wl audit-show <id> --json` (audit exists, `rawOutput` non-empty, content references the ID) or exits non-zero. With `--do-not-persist` the readback of the full report is intentionally skipped (no `rawOutput`); instead, on `Ready to close: Yes` the runner persists ONLY the freshness signal (`auditedAt`/`auditResult` via `wl audit-set` without `--raw-output`) so Herdr/DOWNTIME see the item as freshly audited, and exits non-zero if that refresh fails. `rawOutput` stays null. The dry-run refresh is applied after the terminal status/stage transition, so `auditedAt == updatedAt` holds for an item already in `in_review`.
3. **Verify persistence** — exit 0 does NOT guarantee storage: `wl audit-show <id> --json` must show `success=true`, audit not null, `rawOutput` non-empty with `Ready to close:` marker.
4. **On failure:** re-print, report the error, do NOT mark as recorded.
5. **Closing sentence** (issue-level): `Yes` → "Audit passed. The item is ready for release."; otherwise → "Work item is not ready to close (see above), would you like me to address the gaps in the audit?"

> **Critical:** `persist_audit.py` / `wl audit-set` may return success without storing — **always verify with `wl audit-show`**.
> - `persist_audit.py` internally calls `wl audit-set` then `wl update --audit-text` **without** `--stage`.  Adding `--stage` would cause worklog's `db.update()` to bump `updatedAt`, potentially invalidating freshness checks if `updatedAt` advances past `auditedAt + 60 s` (SA-0MTHC710X003ORZM).  The status/stage transition is applied separately by the runner's `_apply_terminal_lifecycle` after persistence completes.
> - **Ordering contract (SA-0MTHC710X003ORZM):** any `wl comment add` that records an audit result MUST be ordered **before** `persist_audit.py` / `wl audit-set`.  The persisted audit report itself is the record of the audit — no separate post-persist audit-result comment is needed.  A comment added after `wl audit-set` bumps `workItem.updatedAt` via `touchWorkItemUpdatedAt()`, which can push `updatedAt` past `auditedAt + 60 s` and make `isAuditFresh` return stale (⏳) for a just-persisted passed audit.  If a post-persist comment is unavoidable, re-verify freshness via the content-fingerprint gate; the 30 s persistence-write tolerance on the legacy time gate (SA-0MSI3XH34001LLU4, SA-0MTHC710X003ORZM) covers the runner's own writes only.
- Do NOT run arbitrary `wl`/`git` commands outside the authorised flow; use `--debug-log` for debugging.

## Examples

```bash
python3 $(skill_path audit)/scripts/audit_runner.py issue SA-123                  # audit + persist
python3 $(skill_path audit)/scripts/audit_runner.py issue SA-123 --do-not-persist  # dry run (full report not stored; a Yes verdict still refreshes auditedAt/auditResult)
python3 $(skill_path audit)/scripts/audit_runner.py issue SA-123 --force           # in-progress item (bypasses pre-flight guard + freshness)
```

## Script Execution Failure Notice

On runner failure (non-zero exit, timeout, exception), the report is wrapped with an `⚠ Script Execution Failure: <script_name> — <reason>` banner above and below (informational, no state changes; Python module `scripts.failure_notice` from the shared skills-root `scripts/` dir — note it lives one level above the audit scripts, unlike the `$(skill_path audit)/scripts/...` runner/persister; JSON key `script_failure`).

The banner is placed **above** the report, so a wrapped report no longer leads with `Ready to close:`. Persistence still works because `persist_audit.py` submits the report **header-first** (SA-0MW0LRBJM008Q2MC): `wl update --audit-text` accepts only a first non-empty line of exactly `Ready to close: Yes` or `Ready to close: No` and rejects anything else (including the banner) with `audit-invalid-first-line`, so the persister relocates the verdict header to the top while keeping the banner fully visible in the body. The **full report is always preserved in `rawOutput`**: `wl audit-set --raw-output` stores the original report before the `--audit-text` step runs, so `wl audit-show` still exposes the complete per-AC report. A **persistence notice** in the audit-text field therefore means only that the final `--audit-text` step rejected the assembled content and a compact fallback was stored — the notice names the real rejection cause (`audit-invalid-first-line`, E2BIG, or a genuine malformed-JSON error) and its remediation; it never means the verdict itself was lost.

## Common failure modes

- **Silent persistence failure:** `persist_audit.py` / `wl audit-set` returns success without storing — **always verify with `wl audit-show --json`**.
- **Banner-first report rejected (`audit-invalid-first-line`):** `wl update --audit-text` accepts only `Ready to close: Yes` / `Ready to close: No` as the first non-empty line. `persist_audit.py` submits failure-notice-wrapped reports header-first (banner kept in the body), so this is normally handled; a residual `audit-invalid-first-line` means the first-line rule still rejected the content.
- **Persistence notice ≠ lost verdict:** a notice in the audit-text field means that field's content was rejected and a compact fallback was stored — the notice names the real cause and its remediation. The full report is preserved in `rawOutput` and readable via `wl audit-show --json`.
- `wl` unavailable/invalid JSON → report the error, do not claim success.
- Agent-mode response parsing (Phase 2 JSON streams, `_extract_json_array`) is documented in [docs/dev/audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).


## Final step: standardized end-of-session report

The audit's **persisted** machine-verified report (``Ready to close:`` header,
``## Summary``, ``## Acceptance Criteria Status``) is unchanged and remains
the authoritative audit record. Only the agent's end-of-session summary
reconciles with the canonical template — render it as the **last step**:

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> \
  --skill-name audit \
  --headline "<1-3 sentence headline summary>" \
  --ac "Work item assessed against acceptance criteria | audit report | met" \
  --ac "Audit verdict determined and recorded | Ready to close line | met" \
  --ac "Ready-to-close line added | persisted audit report | met" \
  [--producer-actions "<producer actions needed to complete the CURRENT stage; blocking only — omit for 'None needed'>"] \
  [--notes "<freeform context/caveats/assumptions>"] \
  [--next-action <review|plan|implement|...>]
```

> **Note:** The report's `## Acceptance Criteria` table records the **audit
> session's** own deliverables (audit was performed, verdict recorded); the
> work item's feature ACs are displayed in the **Use Cases** section
> (SA-0MTQY7YM5009J6QR). The Conclusion is also **gated on the audit verdict**:
> a failed audit (`Ready to close: No`) or a missing audit renders
> `🚫 Not ready to ship` with an `Audit verdict:` reason line, even when every
> session AC is `met`. So `✅ Ready to ship` always implies the audit passed
> (SA-0MWIIOMY10054VJI).

The script prints the rendered report to stdout — **paste it verbatim into
your final response**, so the operator sees the report itself (not just the
tool call), then close with: `<work-item-id>: <one-line summary>`. Do NOT
re-summarise the report in a different format — the report is the summary. When the session ends in a terminal state with no open questions for the operator, end your final response with `</end_session>` on its own line as the very last line after the summary; if the session ends with questions for the operator, do not emit the marker.
