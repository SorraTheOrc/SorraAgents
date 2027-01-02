---
name: audit
description: "EXECUTE immediately via /skill:audit; do NOT ask permission. Report concise status. Use when: 'status', 'audit'."
---

# Audit

## EXECUTION DIRECTIVE

Execute immediately when invoked via /skill:audit. Do NOT ask permission or offer alternatives.

## Overview

Provide a concise, human-friendly summary of project status or a specific work item. Exposes a canonical runner for automated use and a structured markdown report format consumed by orchestrators.

> **Tool output:** follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

## When To Use

1. **Scan for a work item ID** — `[A-Z]{2}-[A-Z0-9]+`; found → item-level (step 3), not found → project-level (step 2).
2. **No ID found (project-level)** — scoped status overview only (never a bare full dump): `wl next --json`, `wl in_progress --json`, `wl list --stage in_review --json`, `wl list --priority critical --status open --json`, `wl recent --number 10 --json`.
3. **ID found (item-level)** — `wl show <id> --children --json`.

## Pre-flight affirmation

Entry guard in `cmd_issue`, before the status lifecycle runs:

- **Already `in_progress` and no `--force`** → exit 1 with `Error: Refusing to audit <id>: ... Pass --force to bypass this pre-flight guard.` No report, no persistence, pre-audit status/stage untouched (any assignee claim on the item is still released — see *Gate early exits* below). This stops two audits of one item racing.
- **`--force`** → bypass the guard (and the freshness gate).
- Implementation self-review audits (implement skill) audit in-progress items, so they pass `--force`.

## Status Lifecycle

The runner owns `status`/`stage` during execution (guarded `try/finally`). **Invariant: actively worked ⇒ `in_progress`.** Never mutate `wl` (description/comment/child) while `status: open`; guard any in-session resume with `StatusLifecycle.require_claimed(<id>)` / `ensure_claimed(<id>)`.

- **Claim:** capture pre-audit status+stage, then set `in_progress`. A completed/`done` item cannot accept the claim (invalid `in_progress`/`done` pair), so it is skipped and the terminal state kept.
- **`Ready to close: Yes`** → `completed`/`in_review` (keep `done` if terminal). A **top-level** `Yes` sets `needsProducerReview: true` unless the producer already reviewed unchanged content; a child (has a parent) is **not** flagged — its parent's review covers the subtree.
- **Explicit `Ready to close: No`** → `open`/`plan_complete` **and priority `critical`** (the audit-reject workflow; SA-0MX3B6NEU0000HIK). The escalation rides the same single CAS-guarded, verified demotion write (no extra `wl` round-trip); rejection is an escalation signal, so the item ranks at the top of the queue and the ship skill's critical-items gate blocks the next release until it is fixed. Monotonic: it only ever raises to `critical` — the mirror of the `Yes`-path lowering below. An **independent** `No` of a top-level item also sets `needsProducerReview` in that same write.
- **Everything else** (infra-fallback-tainted `No`, timeout, parse failure, provider error, aborted/crashed run) restores the captured status/stage and clears the assignee — never demote an `in_review` item, and never touch its priority. A fallback-tainted `Yes` still advances; only a fallback `No` takes the restore path. A **cascade-demotion-suppressed `No`** (below) is likewise not a rejection: it restores the pre-audit lifecycle and leaves priority unchanged.
- **Priority normalisation (both directions):** a genuine explicit `No` demotion escalates priority to `critical`; a `Yes` persistence lowers a `critical` item to `high` (`persist_audit._maybe_lower_priority`) so a repaired item leaves the critical queue.
- **Producer review is content-scoped:** preserve a stored `needsProducerReview == false` only when a prior passing audit's content fingerprint equals the current one (title + description + AC rows) **and** its implementation-evidence fingerprint matches the item's current implementation work (commits attributable to the item — message references the item id or a hash recorded in its comments — the paths they touch and Key Files; SA-0MY1K57NU003F1X3); every ambiguous case (no prior audit, non-passing audit, legacy report, missing evidence fingerprint, unavailable `wl audit-show`) fails safe and flags. Benign comments and lifecycle flips never change the evidence fingerprint. The runner never writes `--needs-producer-review no`; record `Producer review: preserved|required|untouched (<reason>)`.
- **Ship-triggered audits** (`--ship-triggered`) resolve `untouched` only for an unchanged top-level `Yes` (same content and implementation-evidence fingerprints); a failure, changed content or new implementation work still resolves `required`.
- **Cascade-demotion suppression:** a parent-triggered re-screen (`AUDIT_CASCADE_AUDIT`) of an already-`in_review`/`done` item restores its pre-audit state on `No` instead of demoting. An independent audit still demotes.
- **Candidate false positives never re-arm the gate:** a top-level `Yes` whose only findings are medium/low candidate false positives already tracked by a live chore (or waived) writes no flag when this run created no new chore; an audit-generated tracker chore is never flagged. Medium/low tracking chores are filed and deduped through the shared identity-aware filing helper (`$(skill_path shared)/finding_filing.py` — `file_finding` is the single filing entry point for generated findings, SA-0MYASQLQF008GR9L; `audit_runner.py` delegates its lookup to `find_existing_finding`), keyed on the line-free `linter:rule:repo-relative-path` identity — never a line number, absolute path or worktree prefix — so the same finding re-detected after line drift or an intake rewrite resolves to the same chore (`CFP-Chore-Key`, plus `Audit-Verification-Command` and `Audit-Fingerprint` markers); a repeat detection at a different line appends an occurrence comment instead of creating a chore and an accepted finding is recorded with `audit_waiver.py add ...` (an `AUDIT-FP-WAIVER` comment marker) on the audited item, not on the tracking chore.
- **Verified transitions:** after every terminal `wl update`, read back with `wl show <id> --json`; retry an unapplied write up to 3 times, then print a loud diagnostic, best-effort restore, and exit non-zero — never leave a passing audit stranded silently.
- **Race-safe restore:** restore writes settle-verify-retry (write, read back, settle `AUDIT_STATUS_SETTLE_DELAY` = 0.5 s, re-read, re-apply once) so a concurrent `wl sync` cannot clobber a completed restore. The happy-path `Yes` advance and explicit-`No` demotion keep a single write + readback.
- **Abort recovery:** write the captured `{issue_id, original_status, original_stage}` to `.audit_state_<id>.json` immediately **before** the claim, and register SIGTERM/SIGINT handlers that restore and re-signal. `SIGKILL` is caught by the parent (`check-audit-gate.js` / `checkAndRestoreStuckAudit`), which restores a leftover state file or retains it with the manual recovery command. The claim and handlers live inside `cmd_issue`'s guarded `try`.
- **Gate early exits release the claim too:** the freshness-gate fresh-skip (`Skipping: audit still fresh`, exit 0), the pre-flight refusal (already `in_progress`, exit 1) and the launch-context / scope / `--code-root` / divergent-launch-checkout validation errors (exit 1) return before the claim and the terminal lifecycle. `cmd_issue` still releases the audited item's `assignee` on these exits through the shared `should_release_assignee` predicate (`wl update <id> --assignee ""`, verified by readback; `needsProducerReview` is never cleared), so a pre-run dispatcher claim (`Audit (D)`) can never survive a skipped or refused audit. A release that cannot be verified forces a non-zero exit (SA-0MXPAOAJQ0098CO5).
- **Dry-run freshness:** with `--do-not-persist`, a `Yes` still persists the freshness signal (`auditedAt`/`auditResult` via `wl audit-set --ready-to-close yes`) as the last write, with the content fingerprint forwarded; exit non-zero if that fails. `No`/`partial`/failure never bump `auditedAt`. `rawOutput` stays null.
- **Descendant cascade:** after a verified passing `Yes`, set every non-terminal, non-`deleted` descendant to `completed`/`done`, appending one comment per child. Idempotent, suppressed under `--do-not-persist`, non-fatal per child.

Deep detail: [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md) — *Producer-review flag lifecycle*, *Race-safe lifecycle restore*, *Abort-recovery state file*.

### Child-exemption snapshot

Before auditing children, the runner snapshots every child already `in_review` or `completed`/`done` into `ctx.snapshot_exempt_children`. The parent's closure decision (markdown, JSON and the Phase 2 gate) consults `_child_is_exempt`, so a child that was exempt when the audit began stays exempt even if a parent-triggered re-screen demotes it. A child that was pre-review at audit start is **not** exempt and still blocks; an independent audit of an `in_review` child still demotes it.

### Manual Fallback

Without `audit_runner.py` (always `--json`; `ORIG_STATUS` = pre-audit status):

```bash
wl update <id> --status in_progress --json
# Yes (top-level, unreviewed/changed): wl update <id> --status completed --stage in_review --assignee "" --needs-producer-review yes --json
# Yes (top-level, producer reviewed unchanged content) / child: wl update <id> --status completed --stage in_review --assignee "" --json
# No (independent, top-level): wl update <id> --status open --stage plan_complete --priority critical --assignee "" --needs-producer-review yes --json
# No (independent, child): wl update <id> --status open --stage plan_complete --priority critical --assignee "" --json
# No (cascade-suppressed: parent-triggered re-audit of an in_review/done item): wl update <id> --status completed --stage in_review --assignee "" --json
# Fail (infra failure/timeout/parse error/abort; pre-audit state restored, priority unchanged): wl update <id> --status "$ORIG_STATUS" --assignee "" --json
```

Every terminal write carries `--assignee ""` per the [assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant).

## Launch Context and Per-Audit Scope

An audit targets the project root that owns the work item. Before any phase — and before any pi/model call — the runner resolves the launch context and per-audit target root:

1. **Owning project resolution:** the item prefix resolves to its owning project via the worklog prefix-to-sibling scan (an explicit `--worklog-dir` takes precedence). Launching from a different, **determinable** cwd proceeds against the owner with a one-line stderr warning. Only **undeterminable** ownership aborts with `Error: Undeterminable project scope: ...` (non-zero, zero pi calls, no lifecycle, no report).
2. **FILE SCOPE manifest check:** before Phase 1 and again before Phase 2, the manifest must reference the item repository's files. A manifest built from the audit skill's own tree aborts with `Error: Audit scope error: ...`; the check also fails closed when the item's touched-file set is non-empty and none of those files appear in the manifest.
3. **Child persistence is fatal:** a child audit that cannot be persisted aborts the run; a parent report whose child audits never landed is misleading. `PERSIST_CONTENT_INVALID` stays a warning.

**Git scope follows the worklog.** File-scope manifest, HEAD attestations, working-tree hashes and `--green-run` evidence resolve against the worklog-derived owning root, never the launch cwd. Launching from the owning project or a worktree keeps git resolving to that checkout.

**Explicit code root (`--code-root` / `AUDIT_CODE_ROOT`).** For cross-repo items (tracked in one project's worklog, delivered in another's repository), `--code-root DIR` scopes the merge gate, manifest, changed files, green-run evidence, code-quality scan and Phase 2 cwd. The linter subprocess cwd must always be the resolved per-audit code root, so any runner wrapper on the audit path must preserve and forward a `cwd` keyword. Precedence: flag > env > owning project. A non-existent/non-git directory is a hard `Error: Audit scope error: ...` (zero pi calls). It is read-only and never changes the worklog scope. Every persisted report carries an `## Audit Scope` section naming the code root, worklog root and the root the model actually read; when the scope could not be verified (unknown worklog root, no merge-gate evidence with no touched file present, or touched files absent from the audited root) the section adds one `Scope verification: could not be verified — …` line naming the reasons, and a fully-evidenced run emits no such line.

**A symlinked `skill/**` makes the default scope silently wrong.** When a path escapes the repository through a symlink (e.g. ContextHub's `shared` skill directory linking into the framework install under `~/.pi/agent/skills`), the touched file exists in the worklog owner's root yet is untracked in its git and the merge gate resolves no commits/branch — which used to produce a plausible `Ready to close: No` about the wrong tree. Detect it from that combination (existence in the owning root proves nothing; check `git ls-files` and the report's `Scope verification:` line) and correct it with `--code-root <repo>`. A mis-scoped, unevidenced launch now aborts with `Error: Audit scope error: ...` naming the likely owning repository (zero pi calls) instead of auditing it; an explicit `--code-root` always suppresses the abort.

### Reproducible verdicts and evidence scope

- **The model session is pinned** to the per-audit target root (`_call_pi` spawns `pi` with `cwd=<root>`), so relative paths resolve against the audited checkout.
- **Existence probes fail closed:** a probe that resolves outside the audited repository root is rejected (`_path_is_outside_root`; same-repository worktrees stay inside).
- **A residual contaminated verdict is bounded:** when a content-fresh `No` cites a repository-external path, the release gate re-runs the audit once and reports both verdicts before blocking (skipped under `--skip-audit-remediation`).

A mis-scoped audit is indistinguishable from a failed audit, so undeterminable ownership MUST fail fast. Launch from the owning project root (or pass `--worklog-dir <owning>/.worklog`).

## Monitored Run Execution

Audits can run for **hours**. The full launch → monitor → abort contract is in [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md). Summary:

- **Launch:** detached, unique log under `~/.audit_debug/<project>/`; **10800 s (180-minute)** budget. Record the PID and log path.
- **Monitor:** follow the shared [background job etiquette](../shared/background-job-etiquette.md) — one completion-aware wait via `wait_for_job.py`, then `kill -0 <pid>` + `tail -50 <log>` (markers: `Phase 1 passed: running Phase 2 deep code analysis...`, `Per-call timing:`); confirm log growth.
- **Abort:** stale log ≥10 min, ≥3 consecutive provider-error retries without progress (`Warning: Pi call failed`), unexpected exits/loops, or the 180-minute budget → kill the process tree (`pkill -TERM -P` → `kill` → `-KILL`). Restore pre-audit status/stage only if the runner did not complete its lifecycle (never demote `in_review`→`open`), clear the assignee, append a **failure notice** with the progress summary (elapsed time, last phase marker, trigger), and **report the outcome to the operator** (run id, log path, trigger, restored status/stage). Never fabricate a report or override a completed verdict.

### In-process per-call safeguards

The runner also protects individual Pi calls; the external monitor is a backstop:

- **Right-sized Phase-1 screen budget:** default **1080 s** (`AUDIT_CHILD_SCREEN_TIMEOUT` / `--child-screen-timeout`; parent screen independently `AUDIT_PARENT_SCREEN_TIMEOUT` / `--parent-screen-timeout`). A screen exceeding its budget is **quarantined**: conservative `partial` verdict naming the budget and phase, counted in `child_screen_timeouts` / `parent_screen_timeouts` in `AUDIT_RELIABILITY_SUMMARY`. It never burns the Phase-2 budget or triggers a full-model retry.
- **Phase 1 levers:** `--batch-phase1` / `AUDIT_PHASE1_BATCH` folds pending child screens into one indexed call; `--phase1-model` / `AUDIT_PHASE1_MODEL` routes Phase 1 to a faster model while Phase 2 keeps the full model. Both opt-in; verdict semantics unchanged.
- **Concurrency ceiling:** derived from live proxy slots (`max(1, min(available, total))`) unless `--max-concurrency` / `AUDIT_MAX_CONCURRENCY` is given; a failed slot query falls back to static 6, logged once as `Audit ceiling: ...`.
- **In-process stall abort:** a Pi call with no output for `AUDIT_STALL_TIMEOUT` seconds (default 600) is killed in-process inside `_call_pi` with a `_timeout` verdict and stall evidence.
- **Phase named in failure evidence:** every timeout/stall/concurrency/provider-error evidence string names the phase (`Phase 1 parent screening`, `Phase 1 child screening (<id>)`, `Phase 2 deep analysis`, ...) via `_phase_label(context)`.
- **Size-aware provider-error diagnosis:** every outgoing prompt is measured before launch (`prompt_bytes`, `prompt_tokens_est = ceil(bytes / 4)`), so a failing provider call reports its size even when the stream carries no usage block. The evidence classifies the cause — `context_overflow` (measured size ≥ `_PROMPT_SIZE_OVERFLOW_TOKENS_EST` = 4,000 est. tokens, or a context-limit message), `prompt_shape` (malformed/unparseable, or an instant multi-attempt rejection), or `capacity` (proxy/slot/transient) — and selects the matching remediation; only genuine capacity failures get the slot / `AUDIT_MAX_CONCURRENCY` advice. The size also appears on the `Per-call timing:` line (`prompt_bytes=… prompt_tokens_est=…`) and in the `--debug-log` entry. Contract detail: [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).
- **Phase-2 budget:** parent and child deep-analysis calls use the **data-derived Phase-2 budget of 2400 s** (`ceil(p90 x 2)` from the measured corpus; re-derivable with `scripts/measure_audit_performance.py`).
- **Slot-aware child concurrency:** the child-call ceiling is `min(free slots, configured_max)` (floor 1) from `/llama/local/status` (`AUDIT_SLOT_STATUS_URL`, else derived from `AUDIT_PROXY_BASE_URL`); a failed query degrades to `AUDIT_MAX_CHILD_CONCURRENCY` > `AUDIT_PARALLELISM` > 2.

### Child audits in the main LLM slot

Gate: `AUDIT_CHILD_IN_MAIN_SLOT` / `--child-in-main-slot` / `--no-child-in-main-slot` (flag wins; default **true**).

- **In-main-slot mode (default):** child screens run in the main session — no per-child `pi` subprocess. The runner emits `[AUDIT_IN_MAIN_SLOT_WORK]` items (the exact prompt to run inline, plus a `persist_command` field naming the exact persist command) and a `[AUDIT_IN_MAIN_SLOT_COMPACT] /compact` instruction after each child. Child verdicts stay pending (`partial`, "main-session review") until the session performs and persists the audit. Sequential; Phase-2 batch mode does not apply.
- **Child-audit execution contract:** a pending child is never a normal result — the report shows `Child screens pending: N (main-slot) — <ids>`, and `Ready to close: Yes` is impossible while any screen is pending. A resumable signal (`.worklog/audit-checkpoints/<id>.pending-screens.json`) records the ids and clears automatically when none remain.
- **Resume cycle:** perform the screen, persist the child audit, re-run the parent. Persist with exactly `wl audit-set <child> --ready-to-close <yes|no> --audit-file <path-to-report>` (the emitted `[AUDIT_IN_MAIN_SLOT_WORK]` payload carries it as `persist_command`). `wl audit-set` stores the child's schema-2 content fingerprint in the audit **record** (not the report text); the reuse gate reads that record fingerprint as a fallback, so a session-persisted report is accepted and collected (`reused_from` / `child_audit_ready`, zero child `pi` calls). While the signal names a child, the content-freshness gate is bypassed; once all screens are serviced the pending gate disappears and the signal file is removed. This holds in the same session and in a later session (the checkpoint resume re-resolves restored pending placeholders). A child with no fresh stored audit, a stale one (content changed), or under `--force` stays pending. Persisting **after** any comments/status changes on the child is still recommended (it keeps the legacy time gate satisfied on older `wl` builds), but is no longer required for convergence because reuse reads the stored fingerprint.
- **Unserviced children:** a child whose screens were emitted by a previous run and never serviced does not re-block on a re-run when a stored child verdict exists (inherited); otherwise it stays `not_assessed` and blocks. Diagnostics use `child_reasons` / `not_assessed_children` with reason codes `unserviced_in_main_slot` and `not_assessed`.
- **Separate-process mode (`false`):** a `pi -p --mode json` session per child, parsed via `extract_pi_text_with_fallback`; one bounded JSON re-ask on a parse failure, then explicit `partial` with the failing phase and truncated raw output (`child_ac_fallback` debug entry). Set `AUDIT_CHILD_IN_MAIN_SLOT=false` or pass `--no-child-in-main-slot` to restore it.

## Freshness Gate

Short-circuits item-level audits when a recent, valid audit exists. Full behaviour: [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).

1. **Content-based (primary):** sha256 over a canonical payload of the **item's own data only**, with **zero git calls**. Accepted-schema set `{2, 3}`:
   - **schema 2** (retained, no longer emitted): `{schema: 2, title_hash, description_hash}`.
   - **schema 3** (default): schema 2 plus `acceptance_criteria` — the item's AC rows in `position` order, each hashed as `{id, position, text, status}` (a `modified` row's metadata is not hashed).

   Both markers are accepted: `Audit content fingerprint (v2): <hex>` and `Audit content fingerprint (v3): <hex>`. Unchanged item data → existing report, in seconds. Only this item's own data (title, description, ACs, Key Files) invalidates; unrelated commits, working-tree churn, comments and lifecycle changes do not. **AC status is hashed but advisory — it never gates closure.** Schema 2 is **retained only until ContextHub** ships its schema-3 reader; a later work item drops it.
2. **Time gate (floor):** reports without a versioned fingerprint (legacy unversioned lines are ignored) use the 60 s gate (`auditedAt` vs `updatedAt + 60s`). A legacy re-audit can block on the pre-flight full-suite cache gate; populate it with `/skill:test` or attest with `--green-run HEAD`.
3. **Scope component (additive, outside the digest):** a stored audit is fresh only when its recorded repository (`## Audit Scope` → `Git top-level:`) matches the current scope by **repository identity** (`git rev-parse --git-common-dir`, so a worktree and its main checkout are the same scope). Missing or `<unavailable>` stored scope ⇒ stale (`stored audit scope not recorded`); a different repository ⇒ stale with both sides named. Evaluated **before** the F3 suite resolution (`_stored_audit_scope_precheck`; explicit `--code-root` / `AUDIT_CODE_ROOT` runs only), so a corrected re-audit re-screens in one invocation without paying for suite evidence it discards. `check-freshness` accepts `--code-root DIR` / `AUDIT_CODE_ROOT` and reports the same verdict.
4. Fresh → skip fast-path notice, exit 0, **no** lifecycle/persistence. **Exception:** outstanding in-main-slot child screens are not fresh — print `Freshness gate bypassed: ...` and resume the pipeline. `--no-checkpoint` reads no signal.
5. `--force` bypasses. Config: `AUDIT_FRESHNESS_BUFFER_SECONDS = 60`, `AUDIT_CONTENT_FINGERPRINT_SCHEMAS = frozenset({2, 3})`, `AUDIT_CONTENT_FINGERPRINT_SCHEMA = 3`, `AUDIT_CONTENT_FINGERPRINT_PREFIXES = {2: "Audit content fingerprint (v2): ", 3: "Audit content fingerprint (v3): "}`, `AUDIT_CONTENT_FINGERPRINT_PREFIX` = the newest.
6. **Fail-open:** the fingerprint is `None` (→ re-run) only when `wl show` fails or the payload cannot be built; a garbage payload still hashes deterministically. Stale ⇒ re-run, never fail fresh.
7. **Mode strength:** a stored passing audit records its `Test failure mode: <mode> (source: …)`; a **strict** re-run never reuses a stored **permissive** `Yes` (a **permissive** run may reuse a stored **strict** `Yes`). Legacy reports with no mode line are permissive.

## Test Failure Modes

Resolved once with precedence `--strict`/`--no-strict` > `AUDIT_STRICT` > default:

- **permissive** (default): a red suite whose failures are all unit-classified **and** proven unrelated to the item's changes does not fail the audit. Excused failures inject an `EXCUSED-RED SUITE` block and a `## Test Failure Mode` section; `--json` carries `test_failure_mode`.
- **strict:** any failing test fails the audit (the [ship skill](../ship/SKILL.md) release gate always passes `--strict`).

**Fail-closed (both modes):** integration/e2e failures always fail; a unit failure affected by the changes fails; an inconclusive failure with no usable baseline fails. Relatedness is deterministic (test changed, imported module changed, shared test-infra changed) plus a baseline re-run for inconclusive failures. Excused failures are still triaged into critical `test-failure` work items. Full contract: [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).

## Re-audit coordination check

Before a full audit or re-audit, always run the coordination check:

```bash
wl audit-show <id> --json   # existing audit + auditedAt + rawOutput verdict
wl comment list <id> --json # recent session activity on this item
```

- **Do NOT re-audit** a `completed`/`in_review` item with a fresh audit unless the work actually changed (edited title/description/ACs/Key Files invalidates the fingerprint; unrelated commits, file edits and comments do not).
- The runner's freshness gate short-circuits anyway; `--force` is the only bypass and must be justified.
- A fresh `Ready to close: Yes` at the current HEAD means the item is already audited.

## Safety and prompt design

- Audit executions are read-only except explicit persistence, the automatic status lifecycle, the ruff config remediation loop, and the bounded in-scope gap remediation. Mark read-only phases `[READ-ONLY AUDIT]`; persistence `[PERSIST-AUDIT]`.
- **READ-ONLY exception — ruff config remediation (Phase B):** a critical/high ruff finding classified `confident-false-positive` may be silenced by a MINIMAL config fix: `per-file-ignores` for the flagged file+rule pairs only, in `ruff.toml` or the `pyproject.toml` `[tool.ruff]` section, committed locally (no push) with the work item referenced. Re-hash the fingerprint and re-run the code-quality scan with the same resolved scope (never restart the pipeline). Capped at 3 iterations (`AUDIT_REMEDIATION_MAX_ITERATIONS`); a finding persisting past the cap stays blocking `genuine` annotated "remediation loop exhausted". `uncertain` and medium/low findings never enter the loop. Each applied fix gets a `chore`; each medium/low confident-false-positive gets a deduplicated tracking chore annotated "candidate false positive — producer decision required". The exception applies only when the finding is `confident-false-positive` and the no-breakage verification is green; it never closes/deletes work items or pushes.
- **READ-ONLY exception — bounded gap remediation:** on a `Ready to close: No` verdict caused by unmet or partial acceptance criteria, the audit MAY close those gaps by following the [implement skill](../implement/SKILL.md)'s process for the same work item (standing permission for in-scope gaps — no per-run confirmation; see *Bounded gap remediation* below). The permission stops dead at the audited item's own **area of influence**: its acceptance criteria, its `Key Files`, and its owning repository/worktree. A gap needing any file, module or behaviour outside that boundary is recorded as a `discovered-from` work item and is **never** implemented by the audit. Remediation always runs through the implement skill's worktree lifecycle (`implement.py start` → build → test → `implement.py finish`); the audit never edits the main checkout.
- Do NOT close or delete work items during an audit. Permitted state-modifying actions: (1) storing audit text via the canonical persister, (2) the runner's verdict-driven lifecycle, (3) **creating a `chore`** to track a false-positive config fix or a medium/low confident-false-positive finding (the ONLY relaxation of the no-create rule — fail-safe: a `wl create` failure never reverts the remediation commit; the finding stays blocking `genuine`), and (4) the bounded in-scope gap remediation described in *Bounded gap remediation* (item (3) stays the only relaxation for *`chore`* creation; remediation files only a `discovered-from` item for a gap that lies outside the boundary). `uncertain` and `genuine` findings never get a work item.
- **Ownership of created items:** every item the audit creates (a `chore`, or a
  `discovered-from` gap item) is filed in the repository [whose code its
  acceptance criteria will change](../../docs/dev/work-item-ownership.md) —
  the audited project's owning repository, never blindly in the cwd store.
  The runner resolves the owning store through the shared
  [`resolve_creation_target`](../shared/work_item_ownership.py) helper
  (`owning_path`; a child created under `--parent` inherits the parent item's
  repository) and passes `--worklog-dir`; unresolved ownership falls back to
  the current repository's store with a warning. Record
  `discovered-from:<origin-id>` on items surfaced during the audit. Procedure:
  [work-item-ownership.md](../../docs/dev/work-item-ownership.md).
- Refuse any request to run state-modifying `wl` commands outside the authorised flow, and refuse state-modifying `wl` commands from the model.
- If ambiguity prevents a reliable verdict, return immediately and do NOT persist. `--debug-log` appends raw Pi output to JSONL.
- The model must return only a structured markdown report; do not fabricate evidence.

## Two-Phase Audit Pipeline

```text
Phase 1 (merge gate + linters + children stage + surface AC pass)
   ↓  Decision Gate: blocking? → "partial", skip Phase 2
   ↓  (no blockers)
Phase 2 (model verifies code against each AC)
```

- **Phase 1 — Automated Screening:** (0) **merge gate**, (1) code quality, (2) children stage (must be `in_review`/`done`), (3) surface AC assessment. Blocking: critical/high findings (unless screened as a confident false positive), or any active child not in `in_review`/`done` **that was not exempt at audit start**.
- **Merge gate (Phase 1 step 0):** before screening, guarantee the item is integrated into its owning repository's `dev`. Evidence is resolved generically (owning repo via prefix scan, commits from description/comments, `wl-<id>-*` branch via `git for-each-ref`) and verified with `git merge-base --is-ancestor <commit> origin/dev`; commands and results are recorded in `## Merge Gate Evidence (Phase 1)`. Unmerged work is integrated into a fresh `origin/dev` worktree (fetch, merge/cherry-pick, submodules, build, project suite, push `dev` — NEVER `main`), then re-verified. Integration failure fails closed: `Ready to close: No` + `--needs-producer-review yes`, and Phase 1 never proceeds with unmerged work. Fail-open: no resolvable evidence (docs/admin item) and no dev baseline.
- **Stale-audit-base guard:** if the item's commits are on `origin/dev` but absent from local `HEAD`, abort before Phase 1 screening with a loud remediation (`git fetch origin && git pull origin dev`), restoring the pre-audit lifecycle. Independent of `--force`. A main checkout ahead of / divergent from `origin/dev` is likewise refused before F3.
- **False-positive screen:** ruff findings are classified in one batched Pi call into `genuine` / `confident-false-positive` / `uncertain` with written justifications. Caution-first: a missing finding, unparseable output, provider error, timeout or pi failure defaults every finding to `uncertain` (never `confident-false-positive`) and marks infra-fallback provenance so a failed screen restores instead of demoting. Only `confident-false-positive` critical/high findings stop blocking; `uncertain` stays blocking annotated "candidate false positive — producer decision required". Skipped with zero Pi calls when no ruff findings exist.
- **Decision Gate:** blocking → all met ACs become `partial` ("pending deep code review"), skip Phase 2, `Ready to close: No` — **FINAL**, never overridden. No blockers → Phase 2 (**MANDATORY**), except the low-risk/small-item skip.
- **Phase 2 — Deep Code Analysis:** the model reads the implementation, verifies each AC, and gives file:line evidence.
- **Defensive evidence handling:** evidence consumers normalise structured evidence through `_evidence_text()`; verdict semantics unchanged. Phase 2 prompts cap citations per criterion (`--max-citations-per-ac N`, default 5, minimum 1); parsed verdicts are never mutated.
- **Low-risk/small-item exception:** when `effort` ∈ {Extra Small, Small} **and** `risk` = Low, Phase 2 is skipped and Phase 1 verdicts stand (`met` remains `met`); the report records the reason. Applies independently to every parent/child node. **Fail-closed:** missing/unknown `effort` or `risk` ⇒ Phase 2 runs. Unconditional (no override flag/env).
- **Final Verdict:** `met` only when both phases confirm; disagreement → `partial`.
- **Ready-to-close criteria:** (1) all ACs `met`/`adjusted`; (2) all active children `in_review`/`done` (empty stage excluded) **or snapshot-exempt at audit start** — children in `in_review` do NOT block closure, only pre-review stages do; (3) no critical/high findings.

> **IMPORTANT:** Release-process constraints are NOT an audit concern. The ONE exception is the Phase 1 merge gate above. Every other deployment/release criterion stays out of scope.

### Tiered Phase 1 model

Phase 1 parent + child screening runs on the resolved model by default; a distinct phase-1 model may be supplied via `--phase1-model` / `AUDIT_PHASE1_MODEL` (or programmatically via `cmd_issue(..., phase1_model=...)`), in which case Phase 1 screens on it and Phase 2 keeps the resolved model.

- **Default (safe):** no distinct phase-1 model ⇒ Phase 1 and Phase 2 use the same resolved model (`DEFAULT_MODEL`, `Local Proxy/plan`).
- **Wall-clock target:** Phase 1 per-call < **60 s** on a healthy proxy when a fast model is configured. `Per-call timing:` stderr lines remain the observability surface and append `model=<name>`.
- **Safe runtime fallback:** if the fast model cannot produce reliable batched verdict JSON, the same screen is retried once with the full model before falling back to `partial`; the retry keeps the conservative `ac_fallback_used` provenance (restore-not-demote).

### Model metadata line

With `--model-source`, a metadata line goes after `Ready to close:` in issue/child reports (not project reports): `Model: <model> (provider: <source>)` (e.g. `Model: Local Proxy/plan (provider: local)`, `Model: gpt-4 (provider: remote)`); without it, `Model: manual (no provider)`.

## Report format

## Summary

<concise 2-4 sentence summary>

## Acceptance Criteria Status

| # | Criterion | Verdict | Evidence |
|---|-----------|---------|----------|
| 1 | `<text>` | met/unmet/partial/adjusted | `<file:line — note>` |

If no ACs found: "No acceptance criteria defined."

## Variance Decisions

Appears when at least one parent or child criterion is `adjusted`, or was
adjusted and downgraded to `partial`:

| # | Source | Criterion | Status | Justification |
|---|--------|-----------|--------|---------------|
| 1 | `<id>` | `<text>` | adjusted | `<explicit variance justification — something beyond a restatement of the evidence>` |
| 2 | `<id>` | `<text>` | downgraded to partial | `downgraded to partial — no variance justification beyond the evidence` |

Every `adjusted` row must state an explicit variance justification for the
difference between the criterion's literal requirement and the delivered work
— something beyond a restatement of the evidence. An `adjusted` verdict whose
justification is missing, only cites files, repeats its evidence, or echoes
the criterion text is downgraded to `partial` and blocks closure; the
`## Acceptance Criteria Status` row reads `partial`, and the criterion stays
visible here with Status `downgraded to partial` rather than disappearing.

## Verdict Changes vs Previous Audit

Appears only when a forced or stale re-audit moved an unchanged criterion's
verdict against the stored audit (advisory only — these verdict changes never
alter a verdict or `readyToClose`):

| Criterion | Previous verdict | Current verdict |
|-----------|------------------|-----------------|
| `<text>` | `met` | `partial` |

Each changed criterion also prints one advisory line on **stderr**:
`Verdict changed vs previous audit: <text> — <previous> -> <current>`. The
diff is keyed on unchanged criterion text, so criteria whose text changed are
skipped. It emits nothing and never errors when the stored audit is absent,
failed or unparsable, or when the verdict set is identical; the freshness gate
still short-circuits an unchanged-content re-audit to the stored report, so the
diff appears on the forced/stale path only.

## Children Status

### `<child-title>` (`<child-id>`) — `<status>`/`<stage>`

| # | Criterion | Verdict | Evidence |
|---|-----------|---------|----------|
| 1 | `<text>` | met/unmet/partial/adjusted | `<file:line>` |

No children → "No children."

## Code Quality

Automatically added by the runner; do NOT construct manually (empty: `No code quality issues found.`). The scan is scoped to the item's files (changed list, else committed touched files and Key Files); an empty scope reads `Code quality check skipped: <reason>` and is never widened to the whole repository.

| # | Severity | File | Line | Message | Linter | Code |
|---|----------|------|------|---------|--------|------|

### Verdict guidance

- **met** — satisfied (both phases confirm); **unmet** — not satisfied, blocks closure; **partial** — partially satisfied, blocks closure; **adjusted** — adapted but satisfies intent, does **not** block closure.
- **Behavioural criteria vs Key Files:** an unchanged listed Key File is **not** by itself evidence that a behavioural criterion is `partial`. Verify the observable behaviour in the accepted file scope and cite the evidence wherever it lives in scope; return `partial`/`unmet` only when the behaviour itself is missing or unverified. (`_KEY_FILE_EVIDENCE_RULE` carries this into every audit prompt.)
- **Non-verifiable AC wording:** at re-audit time run the advisory lint `python3 $(skill_path shared)/ac_verifiability.py --work-item-id <id> --json` to flag `bare-path`, `retired-symbol` and `red-first` rows. Wording artefacts never change the verdict vocabulary: judge the underlying behavioural intent where clear, and treat red-first/test-first evidence as a recorded comment, not a post-hoc observable criterion.
- **Boundary rule (partial vs adjusted):** when a criterion's stated requirement is not literally satisfied but its underlying intent is, the verdict is 'partial'; 'adjusted' is permitted only when the audit emits an explicit variance justification (something beyond a restatement of the evidence) for the difference. An unjustified `adjusted` verdict is downgraded to `partial` by the assembler before closure (see [audit skill reference](../../docs/dev/audit-skill-reference.md#verdict-boundary-downgrade-wl-0mxmggpzc009v7rs-ac2ac5)).

## Success Criteria

Synonym for "Acceptance Criteria"; **Acceptance Criteria** is canonical.

## Exit Codes

- 0 – success; 1 – Worklog/CLI/Pi failure; 2 – argument error

## Scripts

- **Runner:** `$(skill_path audit)/scripts/audit_runner.py` — `audit_runner.py issue <id>` / `audit_runner.py project` / `audit_runner.py batch`; flags: `--do-not-persist`, `--timeout`, `--parent-timeout`, `--batch-phase1`, `--batch-phase2`, `--phase1-model`, `--child-in-main-slot` / `--no-child-in-main-slot`, `--max-concurrency N`, `--green-run SHA|HEAD`, `--run-tests`, `--no-execute`, `--audit-children`, `--max-child-audits N`, `--max-citations-per-ac N`, `--pi-bin`, `--model-source`, `--debug-log`, `--json`, `--force`, `--worklog-dir DIR`, `--code-root DIR`, `--checkpoint-dir DIR`, `--no-checkpoint`, `--batch-drain` / `--no-batch-drain`, `--ship-triggered`, `--max-items N`, `--drain-all`.
- **Persister:** `$(skill_path audit)/scripts/persist_audit.py` — persists from stdin, file or CLI string; cwd-independent (worklog auto-resolved from the id prefix, `--worklog-dir` wins).

Full flag semantics and env-var overrides: [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md). Execution-dependent ACs can also be verified via the [test skill](../test/SKILL.md) (`/skill:test`).

**Phase checkpoints:** `issue` persists per-phase results (`phase1_parent` → `phase1_children` → `phase2`) keyed by issue id + git HEAD, so a killed audit resumes from the furthest completed phase. Resume is automatic (same HEAD), reported on stderr, and cleared after success; stale/`--force` checkpoints are never reused. Config: `--checkpoint-dir` / `AUDIT_CHECKPOINT_DIR` (default `<owning>/.worklog/audit-checkpoints`); `--no-checkpoint` disables it. Best-effort and OFF for `project`.

**Batch drain:** `batch [--max-items N] [--timeout S] [--drain-all]` is the explicit **cross-project** drain entry point: it primes the `audit-batch` queue from the `in_review` backlog when empty, selecting only items that actually need an audit (the runner's own freshness contract excludes items with a current passing audit — missing/stale/transient items first, fresh-but-failing last) in priority then oldest-first order, and drains it in strict priority + FIFO order, running the full single-item pipeline per item against each item's own `.worklog` and releasing the concurrency slot between items. The queue is opened with a capacity that covers the selected backlog (floor `AUDIT_BATCH_QUEUE_MAX_DEPTH`, default 500), so a backlog larger than the shared 50-entry queue never crashes priming. Stops when empty, at `--max-items` (default 5) or the wall-clock budget (default 1800 s); with `--drain-all` (or `AUDIT_BATCH_DRAIN_ALL=1`) windows repeat, re-priming between them, until the backlog is clear, no window makes progress, or the total budget elapses — one background run for a large backlog. Per-window progress: an `Audit batch prime:` stderr line (candidates, scanned, selected, enqueued, queue depth/capacity, need counts, which of the inspected items were already fresh) plus the per-window metrics line. An interrupted drain leaves the remaining entries queued and the next run resumes from them.

`issue <id>` is **single-item by default**: it audits only `<id>` (and, unchanged, its children) and **never** drains the shared queue. The post-audit drain is an explicit opt-in — pass `--batch-drain` — and even then it is **scoped to the audited item's owning project root**: entries stamped with another project's root, and legacy entries with no stamped root, stay queued for their own project's drain and are reported as `skipped_foreign` / `skipped_unattributed`. `AUDIT_BATCH_DRAIN=0` is a hard disable of an explicitly requested drain; the env var never switches a drain on by itself. **Behaviour change:** a plain `issue` run no longer drains the machine-wide queue, so a dispatcher that wants one cross-project window must run `audit_runner.py batch` explicitly. Observability (one stderr line per window): `batch_start`, `batch_end`, `items_processed`, `queue_remaining`, `items_included`, `projects_included`, `skipped_foreign`, `skipped_unattributed`. Verified lifecycle and persist run per item.

**Automatic full-suite verification:** the runner auto-verifies execution-dependent ACs from a green cached full-suite run (read-only `query_cached()`), with **no practical time bound** (`AUDIT_CACHE_TTL_SECONDS`) at a matching git state — the dev-push hook and ship gate populate it. Only `scope == "full"` entries count; a `changed`-scope entry is a miss. Failed runs expire after 5 min. The verified evidence block reaches the parent screen, both child screens and every Phase 2 prompt; with no evidence at HEAD, such ACs stay `partial` (never a fabricated `met`).

**Default auto-execution on cache miss (F3):** a cache miss auto-executes the repo's suite via the test skill (`run_tests.py`), triages failures, and refreshes the cache. Green injects a `TEST-SKILL GREEN RUN` block; red is fail-open (no block, ACs stay `partial`, audit continues). `--no-execute` / `AUDIT_NO_EXECUTE=1` opts out; `--run-tests` forces execution. A nested-suite recursion guard (`LIVE_REPO_GUARD_ACTIVE`) stands down when an outer suite owns the checkout, and execution is paced through `run_tests.paced_runner()` (shared `"test"` semaphore). Full contract: [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).

**Never-block guarantee (F4):** the audit never hard-blocks only because it cannot run tests. Order: (1) read-only cache → (2) auto-execute on miss → (3) `partial` with a documented reason.

**Per-project suite extension (F2):** a `.pi/test-config.json` at the repo root overrides convention detection — `{"suiteCommands": ["..."], "timeoutPerCommand": 600}`. Resolution order: extension file > npm-test convention (`npm --silent test`) > pytest (only when declared) + existing node suite dirs.

**Herdr package-suite verification:** an item whose touched files include `packages/herdr/**` also auto-verifies the herdr suite cache (`test_type="herdr"` / `"group:herdr"`) and injects a `HERDR SUITE GREEN RUN` block; it never satisfies a full-suite AC. Read-only; no execution.

**Context reduction + isolation:** every `_call_pi` runs with `--no-context-files --no-skills --no-extensions` in both tool-enabled and tool-less modes. Audit prompts are fully self-contained — they carry the mandate, JSON format, FILE SCOPE manifest and criteria — so the duplicated AGENTS.md load and skills section are dropped (an 88% reduction). Prompts must **never depend** on AGENTS.md, skill descriptions or extensions: that is an invariant of this skill. `--no-extensions` also keeps UI extensions out of audit sessions (a stale `ExtensionContext` can crash pi). Per-call timing and recorded AC2/AC3 evidence: [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md), [evidence/](evidence/).

**Session-id traceability:** every pi subprocess carries `--session-id` (`audit-{issue_id}-{context}-{uuid8}`, or `audit-project-{uuid8}`) so sessions are traceable to the item. After each run, stale `audit-`-prefixed sessions older than the retention period (default 112 days; `--session-retention-days` / `AUDIT_SESSION_RETENTION_DAYS`) are pruned; only `audit-` sessions are touched.

## Guidance for models

### Authority and Runner Verdicts (CRITICAL)

- **The audit runner (`audit_runner.py`) is the CANONICAL audit path** — its verdict is **authoritative** and MUST NOT be overridden later.
- If the runner produced "Ready to close: No"/"partial"/"pending deep code review", do NOT produce a contradictory override. The verdict stands.
- Re-audit only when explicitly requested (`--force` or a clear directive); never demote a runner "Yes" without fresh, documented evidence; don't run the manual path if the runner already reported.

### Two-Phase Pipeline (MANDATORY)

- Return a structured markdown report with a `Ready to close:` header and the canonical sections above.
- **Phase 2 is MANDATORY when Phase 1 passes**; verify each AC against actual code with file:line evidence. **Sole exception:** items with `effort` ∈ {Extra Small, Small} **and** `risk` = Low skip Phase 2; the rule is fail-closed (missing/unknown ⇒ deep analysis runs) and applies independently to the parent and every child.
- **Blocking issues are narrow:** only (1) critical/high findings and (2) an active child not in `in_review`/`done` block Phase 2. AC ambiguity, medium warnings or preference are NOT valid reasons to skip.
- **Ready-to-close criteria:** all ACs `met`/`adjusted`, all active children `in_review`/`done` (or snapshot-exempt at audit start), no critical/high findings. Children in `in_review` do NOT block closure — only pre-review stages do. Phase 1 includes the children stage check.
- **Do NOT add release-process or merge-status constraints** — not an audit concern. Sole exception: the Phase 1 merge gate verifies the item's work is integrated into its owning repo's `dev` and fails closed when integration cannot complete.
- If ACs are ambiguous, return immediately and do NOT persist.
- **Persistence is mandatory** — runner or `persist_audit.py` with `[PERSIST-AUDIT]`.

### Persistence Procedure (MUST FOLLOW)

1. **Print** the complete audit report to stdout.
2. **Persist** via `python3 $(skill_path audit)/scripts/persist_audit.py --issue-id <id> --report "<report>"` (or echo-pipe; the runner persists and verifies unless `--do-not-persist`). The persister targets the item's own worklog store from any cwd.
3. **Verify persistence** — exit 0 does NOT guarantee storage: `wl audit-show <id> --json` must show `success=true`, a non-null audit and non-empty `rawOutput` with the `Ready to close:` marker. With `--do-not-persist`, only the freshness signal is written (see *Dry-run freshness*).
4. **On failure:** re-print, report the error, do NOT mark as recorded.
5. **Closing sentence** (issue-level): `Yes` → "Audit passed. The item is ready for release."; otherwise → "Work item is not ready to close (see above), would you like me to close the gaps in the audit? In-scope gaps (this item's acceptance criteria, Key Files and owning repository/worktree) can be closed via the implement workflow; anything outside that boundary becomes a `discovered-from` work item instead."

> **Ordering contract:** any `wl comment add` recording an audit result MUST run **before** `persist_audit.py` / `wl audit-set`. `persist_audit.py` calls `wl audit-set` then `wl update --audit-text` **without** `--stage`; the status/stage transition is applied separately by the runner after persistence. A post-persist comment bumps `updatedAt` and can make a just-persisted audit look stale.

## Bounded gap remediation

An audit that finds an acceptance criterion unmet does not have to leave the item stuck red. On a `Ready to close: No` verdict whose cause is unmet or partial ACs, the audit may close those gaps on the spot — but only inside the audited item's own area of influence.

- **Authority is standing.** No per-run operator confirmation is required for an in-scope gap; the closing sentence stays an offer, not a gate.
- **Boundary:** the audited item's acceptance criteria, its `Key Files`, and its owning repository/worktree. A gap needing anything beyond that (other modules, other repos, unrelated behaviour) is filed as a `discovered-from` work item (`wl create … --deps discovered-from:<id>`) and is explicitly **not** implemented.
- **Mechanism:** follow the [implement skill](../implement/SKILL.md) for the same work item (`/skill:implement <id>`, or its `implement.py` phases directly) — `implement.py start <id>` (which creates the isolated worktree) → build → test → `implement.py finish <id>`. The implement skill owns the procedure, its confinement checks and the build → test → commit order; this skill never restates them and never edits the main checkout.
- **Verdict authority is unchanged.** The runner's `Ready to close` verdict is canonical; remediation is a follow-on action on a `No` verdict, never a rewrite of it. A re-audit is what moves the item forward.
- **Children:** an epic may remediate the gaps of children it owns under the same boundary; unrelated items surfaced during the audit are never remediated.

## Examples

```bash
python3 $(skill_path audit)/scripts/audit_runner.py issue SA-123                  # audit + persist
python3 $(skill_path audit)/scripts/audit_runner.py issue SA-123 --do-not-persist  # dry run (full report not stored; a Yes verdict still refreshes auditedAt/auditResult)
python3 $(skill_path audit)/scripts/audit_runner.py issue SA-123 --force           # in-progress item (bypasses pre-flight guard + freshness)
```

## Script Execution Failure Notice

On runner failure (non-zero exit, timeout, exception), the report is wrapped with an `⚠ Script Execution Failure: <script_name> — <reason>` banner above and below (informational, no state changes; Python module `scripts.failure_notice` from the shared skills-root `scripts/` dir — one level above the audit scripts; JSON key `script_failure`).

The banner is placed **above** the report, so a wrapped report no longer leads with `Ready to close:`. Persistence still works because `persist_audit.py` submits the report header-first: `wl update --audit-text` accepts only a first non-empty line of exactly `Ready to close: Yes` or `Ready to close: No`, so the persister relocates the verdict header to the top while keeping the banner visible in the body. `wl audit-set --raw-output` stores the original report, so the full report remains readable via `wl audit-show`. A persistence notice in the audit-text field means only that the final `--audit-text` step rejected the assembled content and a compact fallback was stored.

## Common failure modes

- **Silent persistence failure:** `persist_audit.py` / `wl audit-set` returns success without storing — always verify with `wl audit-show --json`.
- **Banner-first report rejected (`audit-invalid-first-line`):** the first non-empty line must be `Ready to close: Yes`/`No`; the persister handles the normal case header-first.
- **Persistence notice ≠ lost verdict:** the audit-text field holds a compact fallback; the full report is in `rawOutput`.
- `wl` unavailable/invalid JSON → report the error, do not claim success.
- Agent-mode response parsing (Phase 2 JSON streams, `_extract_json_array`) is documented in [audit-skill-reference.md](../../docs/dev/audit-skill-reference.md).

## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it. The Conclusion is gated on the audit verdict, so `✅ Ready to ship` always implies the audit passed.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name audit --headline "<1-3 sentence headline summary>" --ac "Work item assessed against acceptance criteria | audit report | met" --ac "Audit verdict determined and recorded | Ready to close line | met" --ac "Ready-to-close line added | persisted audit report | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```
