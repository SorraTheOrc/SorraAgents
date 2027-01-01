# Audit skill — implementation reference

Deep implementation-reference detail relocated from `skill/audit/SKILL.md`
(relocation tracked by SA-0MSLK7SAE0032V9K). The SKILL.md is the agent-facing
operational brief; this document preserves the full implementation reference
for maintainers and for debugging runner behaviour. Workflow semantics are
unchanged — every command/flag documented here is still valid.

> **Tool output:** when this reference tells you to read or search context,
> follow the shared [tool-output budget](../../skill/shared/tool-output-budget.md)
> — `jq` over `cat`, capped searches, ~10 KB per result.

## Monitored Run Execution

Audits invoked via the canonical runner (`python3 ./scripts/audit_runner.py
issue <id>` / `project <id>`) can legitimately run for **hours** — Phase 1 +
Phase 2 with children, a child audit cascade (`--audit-children`), or a large
project audit. This section defines the agent-side
**launch → monitor → abort** contract so that:

- a default bash-tool timeout can never kill a long run mid-audit,
- all output is captured to a log file the agent can inspect, and
- a run that goes astray is stopped cleanly with the work item left in a
  recoverable state.

This is **guidance for the agent invoking the runner** — it does not change
`audit_runner.py` / `persist_audit.py` behaviour.

### Launch

1. **Capture the pre-audit state.** Before launching, record the work item's
   current `status`/`stage` so an abort can restore them exactly:

   ```bash
   wl show <id> --json   # note workItem.status and workItem.stage
   ```

2. **Launch detached with output captured.** Start the runner in the
   background, fully detached from the bash tool, with stdout+stderr
   redirected to a **unique** log file under `~/.audit_debug/<project>/`
   (the same directory family as the runner's own debug logs):

   ```bash
   mkdir -p ~/.audit_debug/<project>
   LOG=~/.audit_debug/<project>/audit_run_<work-item-id>_$(date +%Y%m%dT%H%M%S).log
   nohup python3 ./scripts/audit_runner.py issue <id> [flags] > "$LOG" 2>&1 &
   disown
   echo "PID $! LOG $LOG"   # record both for the monitor step
   ```

   - The log name is **always unique per run**
     (`audit_run_<work-item-id>_<timestamp>.log`) — never a fixed shared
     path (e.g. never `/tmp/audit.log`).
   - Record the PID and the absolute log path; both are needed by the
     monitor step.
   - This is the **launch** step of the shared [background job
     etiquette](../../skill/shared/background-job-etiquette.md) pattern;
     the **wait** step is completion-aware via `wait_for_job.py` (see
     [Monitor](#monitor) below), never a fixed `sleep N` poll.

3. **Enforce a 180-minute hard budget.** The whole run must finish within
   **10800s (180 min)** of launch. This is the agent-side outer budget —
   distinct from the runner's per-call `CALL_PI_TIMEOUT` (2400s default —
   the data-derived Phase-2 budget, `--timeout` / `AUDIT_PI_TIMEOUT`) and its
   child-count-scaled parent
   elapsed-time guard (`--parent-timeout` / `AUDIT_PARENT_TIMEOUT`). When the
   180-minute budget is exhausted the run MUST be aborted (see Abort &
   Mitigate below).

4. **Foreground fallback.** If a detached launch is not possible (e.g. the
   harness does not keep background processes between bash-tool calls) and a
   foreground call is used instead, the bash-tool call MUST be given a
   timeout `>= 10800s` (180 min). If neither a detached launch nor a
   `>= 10800s` tool timeout is available, **refuse to start the run**: an
   unmonitorable audit must not be launched.

### Monitor

While the run is active, follow the shared
[background job etiquette](../../skill/shared/background-job-etiquette.md):
launch → prepare other work → **one completion-aware wait with progress** via
`wait_for_job.py` → collect the result. Do not fixed `sleep N`-poll the run
(SA-0MVCX570P003VLBK). In practice:

1. **Wait completion-aware** — `python3 ../../skill/shared/wait_for_job.py
   --pid <pid> --log <log> --timeout 10800 --interval 60 --message
   "audit <work-item-id>"` returns the moment the run exits (and emits a
   timestamped heartbeat once a minute so the pane shows progress). Here
   `--pid` supplies the completion marker and `--log` merely tails output;
   add `--pattern <regex>` to also complete on a log match.
2. **Alive check** (between heartbeats, on interest) — `kill -0 <pid>`
   (exit 0 = still running).
3. **Tail the log** — `tail -50 <log>` and look for the runner's stderr
   progress markers:
   - `Phase 1 passed: running Phase 2 deep code analysis...`
     (Phase 1 → Phase 2 transition),
   - `Per-call timing: issue_id=... context=... elapsed_seconds=...` lines
     (per-call instrumentation; a run stuck on one long call shows a
     growing elapsed_seconds with no new context).
4. **Confirm log growth** — the log file must grow between checks; a log
   that stopped growing is a stall signal (see Abort & Mitigate).
5. **Report to the operator** — on each check, report the elapsed time since
   launch and the current phase (e.g. "Phase 1", "Phase 2 deep analysis",
   "child audit cascade").

### Abort & Mitigate

**Going-astray triggers** — any one of the following requires stopping the
run:

- **(a) Stall** — no new log output for ≥10 minutes (the log size has not
  grown and no new phase/timing line appeared).
- **(b) Repeated failures** — ≥3 consecutive `Warning: Pi call failed` /
  provider-error retries with no progress (no new phase marker since the
  failures began).
- **(c) Other agent-determined signals** — unexpected process exit, error
  loops, or output that violates the audit contract (e.g. an attempt to
  execute state-modifying commands outside the authorised flow).
- **(d) Budget exhaustion** — 180 minutes elapsed since launch.

**Abort procedure** — on any trigger:

1. **Kill the process tree.** `pkill -TERM -P <pid>` (children first), then
   `kill <pid>`; escalate to `kill -KILL <pid>` if the process does not exit.
2. **Restore the pre-audit state** — ONLY when the runner did not already
   complete its verdict-driven lifecycle (no verdict line was printed and no
   terminal status transition was observed). Mirror the runner's own failure
   fallback semantics: restore the `status`/`stage` captured before launch
   and clear the assignee:

   ```bash
   wl update <id> --status <pre-audit-status> --stage <pre-audit-stage> --assignee "" --json
   ```

   A transient abort must **never demote** an `in_review` item to `open` —
   restore exactly what was captured (fall back to `open`/`plan_complete`
   only when the pre-audit state could not be determined).  If the captured
   (status, stage) pair is known to be invalid (e.g. `blocked`/`in_review`,
   which `wl` rejects), coerce the stage to `plan_complete` while preserving
   the status, so the restore succeeds (SA-0MUIVCJLW000RUC1).
3. **Append a failure notice** to the run log with a progress summary:
   elapsed time, the last phase marker seen, and the trigger that caused the
   abort.
4. **Report the outcome** to the operator (run id, log path, trigger,
   restored status/stage).

**Never** persist a fabricated audit report on abort, and **never** override
or contradict a runner verdict that already completed its lifecycle: if the
runner finished, its verdict and status transitions stand untouched.

### Phase checkpoints (SA-0MT6EZUS9004FJ9T) — resume after a kill

Because a run can be killed at any point (stall abort, budget exhaustion,
bash-tool timeout, `kill`), the runner persists **partial progress per phase**
so the next `audit_runner.py issue <id>` run resumes instead of redoing the
whole audit:

- **Phases:** `phase1_parent` (parent AC screening) → `phase1_children`
  (child screenings + child audit persistence) → `phase2` (deep analysis +
  final state). Each completed phase saves its accumulated results
  (`ac_results`, `child_results`, `child_persist_results`, `phase2_completed`,
  `phase2_skip_note`) atomically to a JSON checkpoint file.
- **Resume (AC2):** on the next run (same issue id **and** same git HEAD sha)
  completed phases are skipped — e.g. a completed parent screening SKIPS the
  Phase 1 Pi call entirely and restores the stored AC verdicts; a completed
  `phase1_children` restores the child verdicts and re-runs only the Phase 2
  segment for children that still need deep analysis. An in-progress
  (interrupted) phase is always re-run from its start.
- **Budget-exceeded children resume (SA-0MU32T6O0001UALR /
  SA-0MU33XG8P004GX8K):** the ONE exception to "completed phase → skip". When
  the parent-process elapsed-time guard trips, each remaining child is
  recorded with a single `partial (budget exceeded)` AC result and a
  per-child marker `phases[phase1_children].budget_exceeded[<child-id>]` is
  written to the checkpoint **immediately** (mid-phase — never deferred to
  phase completion) so an interrupted/killed run still leaves a resumable
  record. On a resumed run (same issue id + HEAD) exactly the marked children
  are re-audited in Phase 1 and their markers cleared; every other
  (completed) child result is restored untouched. If Phase 2 had already
  completed, only the affected children are deep-analysed (`skip_parent_deep`)
  — the completed parent deep analysis is never re-run. The checkpoint is KEPT
  while any marker remains and cleared only once all budget-exceeded children
  have been re-audited.
- **Timeout reporting (AC4):** the resume banner on stderr prints which
  phases completed and which phase the previous run died in, e.g.
  `[checkpoint] Resuming audit for SA-123: completed=['Phase 1 parent
  screening']; previous run interrupted during Phase 1 child screenings`.
- **Config (AC3):** `--checkpoint-dir DIR` / `AUDIT_CHECKPOINT_DIR`
  (default `<owning-repo>/.worklog/audit-checkpoints`); `--no-checkpoint`
  disables checkpointing (byte-identical pre-change behaviour).
- **Safety:** stale checkpoints from a different git HEAD are never reused;
  `--force` always starts fresh (clears any checkpoint); the file is removed
  after a successful run so a finished audit never resumes.
- **Best-effort:** any checkpoint read/write/validation failure prints a
  warning and disables checkpointing for that run — it never affects the
  audit verdict or the exit code. Checkpointing applies to `issue` audits
  only; `audit project` runs are out of scope.

## Abort-recovery state file is write-only for the runner (SA-0MTRH8C5O005URGR)

When an audit begins, the runner writes the captured pre-audit
`{issue_id, original_status, original_stage}` to a state file
(`.audit_state_<id>.json` in `$AUDIT_ABSTATE_FILE`, else the explicit
`--worklog-dir`, else `/tmp`) immediately **before** the `in_progress`
claim, and removes it on normal exit and in its SIGTERM/SIGINT handlers.
The runner **never reads this file back** — it only writes
(`_write_audit_state_file`) and removes (`_remove_audit_state_file`) it.
The file exists solely for the **parent** process:
`skill/ship/scripts/check-audit-gate.js` (and `refresh-audits.js` via
`attemptAuditRemediation`) reads a leftover state file after the child exits
and restores the pre-audit status itself. A stale state file therefore
cannot short-circuit or distort a retry: the runner's verdict, counters and
retry path are unaffected by whatever the file contains, and a leftover file
only triggers a parent-side restore after an uncatchable kill (`SIGKILL`).

## Race-safe lifecycle restore (SA-0MW7Z77KI005MK0B)

A concurrent `wl sync` (pull -> merge -> push, last-writer-wins on a stale
snapshot — the WL-0MUXA5RI2009EUTJ class) can overwrite a lifecycle restore
**after** its readback confirmed it, leaving a `completed`/`in_review` item
stranded at a stale `open`/`plan_complete`. Every restore path is therefore
verified and race-bounded:

- **In-run restores (Python).** `_apply_terminal_lifecycle`'s restore
  branches (failure / fallback-tainted `No` / cascade-suppressed demotion)
  and `_restore_pre_audit_state_on_failure` use a bounded
  **settle-verify-retry**: apply the write, verify via `wl show <id> --json`
  (up to `_STATUS_RESTORE_MAX_ATTEMPTS` = 3 attempts with linear backoff), then
  sleep `AUDIT_STATUS_SETTLE_DELAY` (default 0.5 s), re-read, and re-apply the
  identical write once if it was clobbered. An unverified restore prints a
  loud diagnostic (naming the manual `wl update` recovery command) and the
  run exits **non-zero** — a restore is never reported as success unverified.
  The happy-path `Yes` advance and the deliberate explicit-`No` demotion keep
  the single write + readback (no settle re-read), so audit duration is not
  regressed. Restore writes reuse the shared claim-release predicate
  (`shared.claim_release.should_release_assignee`), so the assignee-release
  invariant matches `StatusLifecycle`.
- **Claim inside the guard.** The `in_progress` claim, its abort state file
  and the SIGTERM/SIGINT handlers are applied by `_claim_audit_lifecycle`
  **inside** `cmd_issue`'s guarded `try` region, so an exception raised
  immediately after the claim (audit-lease acquisition, checkpoint-store open)
  or a `KeyboardInterrupt` still restores the captured pre-audit state. The
  gate's early-return paths (freshness skip, pre-flight refusal) never claim.
- **Parent-side restore (JS).** `check-audit-gate.js::checkAndRestoreStuckAudit`
  reads the restore back via `wl show <id> --json`, retries the identical
  `wl update` once if a concurrent `wl sync` clobbered it, and **retains** the
  `.audit_state_<id>.json` file (warning loudly with the manual recovery
  command) when the restore cannot be verified — so a later gate run retries.
  The file is deleted only after a verified restore. Every consumer of the
  abort state file routes through this single verified helper.

**Contract.** Only a genuine explicit `Ready to close: No` demotes the item to
`open`/`plan_complete` (the audit-reject workflow, deliberately and verified).
An infra-fallback-tainted `No`, a timeout, a parse failure, a provider error,
or an aborted/crashed audit never demotes — it restores the captured
pre-audit state. No audit path leaves an item at `open`/`plan_complete` or
`in_progress` as a side effect.

Bounded retry budget: 3 attempts (linear backoff 0.5 s, 1.0 s) per lifecycle
write + one settle re-apply; the restore adds at most two extra `wl show`
reads on failure paths and none on the passing advance.

**CAS-guarded restore writes (SA-0MWFMV31W00532T3 AC5).** Restore and
demotion writes are conditional on the lifecycle read immediately before
them: `wl update` is issued with `--if-status <observed status>` and
`--if-stage <observed stage>`, so a concurrent writer that moved the item
between the read and the write makes the write fail with `stale` and the
bounded retry re-reads instead of clobbering it. When the item already
carries the target status/stage and holds no releasable claim — and the
command carries no other side-effect flag such as
`--needs-producer-review` — the write is skipped entirely: there is nothing
to say. This costs one extra `wl show` per restore *attempt* (the guard read,
distinct from the claim-release read and the readback verification); the
passing `Ready to close: Yes` advance remains unguarded and still makes
exactly one readback, so audit duration on the happy path is unchanged.

## Pre-flight affirmation guard

Entry guard in `cmd_issue` (SA-0MSL1Z1WU005O5IY) preventing two audits of the same work item from racing. The SKILL.md long documented a "pre-flight affirmation" with no code behind it; this guard makes docs and code agree.

### Behaviour

1. After the read-only gates (freshness, full-suite cache) but **before** the status lifecycle, the runner fetches the item and checks its current status.
2. If the item is already `in_progress` at entry and `--force` is NOT given → abort: `Error: Refusing to audit <id>: the work item is already in_progress (a concurrent audit or implementation owns it). Pass --force to bypass this pre-flight guard.` Exit code 1, **no** report, **no** persistence, **no** status transition (the runner never sets `in_progress` itself, so the pre-audit state is preserved exactly). JSON mode emits `{"error": ..., "pre_flight": {"issue_id", "status", "bypass": "--force"}}`.
3. `--force` bypasses the guard and proceeds (also bypasses the freshness gate).
4. Any other status (`open`, `completed`, …) audits normally without `--force`.

### Why

The concurrency semaphore (`skill/shared/process_semaphore.py`) caps pi subprocesses host-wide but cannot see per-item claims: two audits of the same item would both set `in_progress`, both run the pipeline, and the last writer would win on persist + status transition. `in_progress` at entry is the reliable signal that another audit (or an implementation claim) owns the item.

> Implementation self-review audits (implement skill Step 6) audit in-progress items and therefore pass `--force`.

## Phase 1 merge gate (SA-0MT456M27001LRTL)

At the very start of Phase 1 (after the item fetch, BEFORE the code-quality scan, children-stage check, or surface AC assessment) the runner guarantees the item under audit is integrated into its owning repository's `dev` branch.

### Resolution (generic, never hardcoded)

The item's integration evidence is derived from the item itself:

1. **Owning repo** — the worklog prefix-to-sibling scan already resolves the owning project root (`_resolve_owning_project_root`); git commands run PLAIN and the cwd-aware runner pins them to the owning repo when the launch cwd differs (SA-0MSLLGDW00098UCC).
2. **Feature branch** — `git for-each-ref refs/heads/wl-<id>-*`; only refs matching `wl-<id>-` with a 40-hex object name are accepted (mocked/garbage output is never treated as evidence).
3. **Commits** — 7–40 hex shas referenced in the item's description and comments. Decimal-literal adjacency is excluded (`<digits>.<digits>`), so numeric values whose digits happen to be hex-compatible (e.g. `0.23290948243196963` in a test-failure message) are never mined as phantom candidates that would fail to integrate and spuriously block the gate (SA-0MTECRNGR000VKLV). A sha that merely ends a sentence (`… see commit <sha>.`) is still matched.

### Verify → integrate → fail closed (AC1–AC3)

- **Verify:** `git fetch origin dev` (best-effort), then `git merge-base --is-ancestor <candidate> origin/dev` for each candidate (branch first). Command + result are recorded; ANY positive ancestor check makes the item merged.
- **No baseline:** an owning repo with neither `origin/dev` nor a local `dev` has no integration target — recorded as non-blocking (never an integration trigger).
- **Integrate (when evidence exists, not merged, baseline present):** fetch `dev`; fresh detached worktree at `origin/dev`; merge `--no-ff` the feature branch (or cherry-pick each candidate NOT already in `dev`); populate tracked submodules (`_ensure_worktree_submodules`, fail-open — **before** the `node_modules` symlink and the build, SA-0MW7Z6WRO00242Z3); materialise the audited commit's declared `ignoreDirtyPaths` (`materialise_expected_dirty_paths` — same shared helper as the execution worktree, ordered **after** submodule init and **before** the root `node_modules` symlink and build, fail-open; shared contract in [worktree-bootstrap.md](worktree-bootstrap.md)); provision the owning repo's root **and** vendored `node_modules` (`_provision_worktree_dependencies` — link-only, never npm-install inside a worktree; see *Vendored dependency provisioning + infrastructure classification* below); build (`npm run build`, **skipped when the repo has no `scripts.build` entry** — docs-only/Python-only repos, SA-0MT9607Q5009JA2V); run the project test suite (test-skill runner, `run_suite("all")`); then push `HEAD:refs/heads/dev` — NEVER `main`. Post-merge the pushed sha is re-verified as an ancestor of `origin/dev`.
- **Integration-worktree submodules (SA-0MW7Z6WRO00242Z3):** `git worktree add` never populates a tracked gitlink, so a repo that vendors a submodule (e.g. tce-the-rising's `core/`) built against an **empty** directory and the gate reported a false-negative `Integration failed: build failed` on a tree that builds green in the populated checkout. `_integrate_into_dev` now calls the shared `_ensure_worktree_submodules` — the same fail-open helper the F3 execution worktree uses (SA-0MW4ZRLSI005PHL6) — after the commits are integrated and **before** the `node_modules` symlink/build (ordering hazard SA-0MVTOR53E003IIEQ). It runs `git -c protocol.file.allow=always submodule update --init --recursive` (600 s timeout, repository-overriding git env scrubbed) and appends `submodules initialised in integration worktree` (or `submodule initialisation skipped/failed (best-effort)`) to the integration evidence. **Fail-open is mandatory:** a repo without `.gitmodules` is unaffected (the helper is a no-op) and any init failure logs the best-effort note without aborting the audit.
- **Conditional build (SA-0MT9607Q5009JA2V):** `_has_build_script()` reads the root `package.json` directly (no npm needed) and skips the build step when the file is missing or has no `scripts.build` entry, recording "No build script … — skipped" as a non-blocking evidence note. Malformed JSON or a non-object `scripts` value counts as "no build script" (fail-open — a broken manifest never blocks the gate). A repo WITH a build script runs `npm run build` unchanged and still fails the gate on a non-zero exit. Mirrors the implement skill's `run_build()` / `_has_build_script()` convention (SA-0MSM6JHG9002CZA1).
- **Fail closed (AC3):** when integration cannot complete (fetch/ref failure, conflicts, build/test failure, push failure, or any unexpected error after evidence resolution) the gate emits "Ready to close: No" (+ `--needs-producer-review yes` via the independent no-verdict branch — a cascade-demotion-suppressed `No` leaves the flag untouched, see *Producer-review flag lifecycle*) — the pipeline never proceeds past Phase 1 with unmerged work. No rest of Phase 1 screening and no Phase 2 run (assessment would be misleading against unmerged code).
- **Fail open (never blockers):** items with NO resolvable evidence (docs/admin items — no feature branch, no referenced commits) and repos with NO dev baseline proceed with the gate recorded as a note.

### Stale-audit-base guard (SA-0MT9EK1UU000DT1R)

The gate verifies integration against `origin/dev` (`git fetch origin dev` + `merge-base --is-ancestor`), but EVERY other git-derived audit ingredient — the audited HEAD sha, the file-scope manifest, the changed-files list (`git diff --name-only HEAD`), the repo index (`git ls-files`), the touched-file working-tree state, and the green-run attestation — resolves against the **local checkout at the launch cwd** (cwd-aware runner, SA-0MSLLGDW00098UCC). When that checkout is stale (local `dev` behind `origin/dev`), the merge gate passes yet Phase 1/2 run against a tree MISSING the delivered commits — producing false `unmet`/`partial` verdicts that agents report as "audit run against a stale HEAD" (incidents: SA-0MSUZAJPC003BS66, SA-0MSN2ULOF007JJ35 — audits from local `030debfd` while `origin/dev` was `ddc6f6f5`).

**Guard behaviour** (`_audit_base_freshness` / `_audit_base_freshness_guard_passes` in `audit_runner.py`):

- After the gate concludes the item's work is on `origin/dev` (verified merged OR just integrated), the guard runs `git merge-base --is-ancestor <candidate> origin/dev` → `… HEAD` for each candidate (the item's commits + branch object + the integration's pushed sha — important when cherry-pick created new shas). A candidate that is an ancestor of `origin/dev` but NOT of local `HEAD` marks the audit base **stale**.
- **Stale → abort before Phase 1 screening:** non-zero exit, loud stderr (or `{"stale_audit_base": …}` JSON in `--json` mode), per-commit evidence appended to `## Merge Gate Evidence (Phase 1)`. No verdict and NO persisted report — a misleading report is never produced. Remediation tells the caller to run `git fetch origin && git pull origin dev` in the owning project's main checkout (or launch the audit from a checkout containing the delivered commit) and re-run.
- **Lifecycle:** the abort is independent of `--force` and the item is NOT demoted (`--needs-producer-review` is never set by this guard) — the finally block restores the pre-audit status/stage; the item is fine, the checkout is stale.
- **Fail-open:** a candidate that is NOT an ancestor of `origin/dev` (unrelated/context citation, unresolvable sha) is skipped; a git error while verifying presence in `HEAD` treats the commit as present; items with no resolvable evidence never reach the guard.

Evidence surfaces in the report under `## Merge Gate Evidence (Phase 1)` (before the Code Quality section) and in JSON payloads as `{merge_gate: {merged, blocker, reason}}`.

### Fresh origin/dev execution worktree + ahead/divergent guard (SA-0MW4ZRLSI005PHL6)

The stale-audit-base guard above only flags the **behind** case (delivered on `origin/dev`, absent from local `HEAD`). It does not flag a main checkout that carries **un-pushed in-flight commits** (ahead of / divergent from `origin/dev`) and it does not move execution out of the launch checkout. The 2026-11-06 RISE-0MW19AROF0035FRH incident was exactly that shape: the main checkout's `dev` held one un-pushed commit touching `risingMatchHarness.ts`/`src/TheRisingAdversary.ts` and was six commits *behind* `origin/dev`; the F3 full-suite gate ran `npm test` in that contaminated checkout, failed four integration suites, and emitted a spurious AC8 `partial` / `Ready to close: No` for an item whose own scope was green at its tip.

Two complementary mechanisms (both in `audit_runner.py`) close the gap:

1. **Fresh origin/dev execution worktree (AC1)** — before F3 suite execution, `_phase_gate` calls `_create_execution_worktree(owning_root, runner, issue_id, code_root=…)`: it fetches `origin/dev`, creates a **detached** worktree at the latest `origin/dev` (`<host>/.worklog/worktrees/audit-exec-<id>`), initialises git submodules via the shared fail-open `_ensure_worktree_submodules` — the same helper the integration worktree uses, SA-0MW7Z6WRO00242Z3 — materialises the audited commit's declared `ignoreDirtyPaths` (`materialise_expected_dirty_paths` — after submodule init, before the root `node_modules` symlink and build, fail-open; shared contract in [worktree-bootstrap.md](worktree-bootstrap.md)) and then provisions the shared **root and vendored** `node_modules` (`_provision_worktree_dependencies`; see *Vendored dependency provisioning + infrastructure classification* below; ordering hazard SA-0MVTOR53E003IIEQ; conventions SA-0MSN52GGN002B0AZ / SA-0MSGS763C006SM1B), and sets `ctx.execution_worktree`. The worktree is hosted on `_execution_worktree_host(code_root, owning_root)` — the **code root** for a `--code-root` audit (a worktree of the code repository belongs inside it; hosting it under the worklog owner made in-suite repo-root/`wl` resolution reach the wrong project, SA-0MWO59J9T002IQ63) and the owning root otherwise; the shared `node_modules` symlink follows the same host root. Both F3 `_run_tests_via_test_skill` calls use `ctx.execution_root` (the worktree, else `per_audit_root`), so **the suite never executes from the launch checkout**. Teardown runs on every exit path (see *Teardown on every exit path* below). The green-cache query (`_auto_green_run_outcome`) stays at `per_audit_root`, so a clean launch with a populated cache still skips execution (AC5); a cache miss executes fresh at the clean base — a cold worktree cache is **expected**, not a regression (cache keys are cwd-scoped, `test_cache.py`; SA-0MVCTZRZD004CE3L). A mocked/garbage runner that answers git with a JSON blob is rejected: `_looks_like_sha` validates `origin/dev` and ahead-commit output, and the worktree path must exist with a `.git` file, so unit-test fakes fail open rather than fabricating a worktree.
2. **Ahead/divergent guard (AC2)** — `_launch_checkout_divergence(owning_root, runner, launch_root)` returns divergent when `git rev-list origin/dev..HEAD` is non-empty, i.e. local `HEAD` contains commits absent from `origin/dev`. `_phase_gate` evaluates it **right after owning-root resolution and before F3 auto-execution**, so a contaminated suite never runs (and never triages spurious `test-failure` children). It is also applied belt-and-braces inside `_audit_base_freshness` (the merge-gate evidence), marking the base stale. **Scope (AC5):** only fires when the launch checkout IS the owning repo's main checkout (`launch_root.resolve() == owning_root.resolve()`); a feature-worktree launch legitimately sits ahead of `origin/dev` and is unaffected. Fail-open on any git error or an unresolvable `origin/dev`.

**Pre-flight validation (SA-0MWZAU93A0076S3D).** Immediately after `_create_execution_worktree` — and before any F3 suite execution — `_phase_gate` calls `_validate_execution_worktree(path, runner)`, which fails open with a diagnostic when: the worktree path is missing, its `.git` file is missing, `git -C <path> ls-files` is empty (a registered-but-unpopulated tree), or `full_suite_commands(path)` yields no command (a zero-command run). A broken tree is never executed against and never triaged: `ctx.execution_worktree` stays set (so `cmd_issue`'s finally still removes it), but `ctx.execution_worktree_invalid` is `True`, so `ctx.execution_root` falls back to `per_audit_root` and both F3 `_run_tests_via_test_skill` call sites are skipped. The diagnostic names the path and the failed check in the merge-gate evidence (and on stderr); the audit continues to a fail-open partial verdict. This closes the 2026-11-27T15:45–16:10Z incident where a partially populated `audit-exec-SA-0MWI3MT6L004K1L7` worktree made pytest import its `tests/` but not the package under test, and that execution-environment failure was triaged into a phantom critical `test-failure` child.

**Zero-command / execution-environment diagnostic (SA-0MWZAUA3G002CRAF).** A suite run that executed **nothing** carries no verdict, so `_run_tests_via_test_skill` never triages it. When a command cannot be spawned (`notice = command not found: <path>`) or the resolved command set is empty (`commands=0`), the result records an `execution_environment` field (`notice_code` `command_not_found` / `no_commands_executed`, a human-readable `reason`) and returns with **no triage** — no critical `test-failure` item is created or linked, and the execution-dependent ACs stay partial. This is the command-accounting/triage agreement the observed incident lacked: the same signal that makes the run `commands=0` also suppresses triage. The triage helper enforces the same contract independently (see [test-skill-reference.md](test-skill-reference.md#execution-environment-suppression-sa-0mwzaua3g002craf)), so neither caller can mint an item from an execution-environment failure.

**Teardown on every exit path (SA-0MWZAUB14008EOZQ).** The execution worktree is removed on **every** outcome — green suite, red suite, a pre-flight validation abort, an unhandled error, and the SIGTERM/SIGINT abort-signal path (SIGTERM skips Python `finally`, so `_register_abort_signal_handlers` takes an `execution_worktree_cleanup` callback that removes the worktree before re-raising). `_phase_gate` publishes the cleanup context in `_ACTIVE_EXECUTION_WORKTREE` as soon as the worktree is created (even a validation-failed tree is retained for teardown); `cmd_issue`'s `finally` clears it. `_remove_execution_worktree(...)` also removes the canonical `<host>/.worklog/worktrees/audit-exec-<id>` path when the retained path is empty (a creation/validation failure) and runs `git worktree prune` so a residual registration from a crashed `worktree add` or an earlier run's leak is swept — `git worktree list` is clean afterwards. Every step is best-effort and fail-open: a cleanup failure is logged, never aborts the audit.

**File-scope base (AC3).** The Phase 1/2 file-scope manifest's repository index resolves against `ctx.execution_root` (the fresh worktree) so evidence never reflects a stale/dirty layout; changed-file and touched-file resolution retain the guard-protected owning runner (after AC2, an ahead/divergent main checkout is refused, and a clean launch's tree is identical).

**Submodule dependency links (RISE-0MX5MG7A7007FILH).** Both bootstrap paths
(the execution worktree and the merge-gate integration worktree) call
`_link_submodule_node_modules(worktree, host_root)` immediately after
`_ensure_worktree_submodules` — never before it, because a `node_modules` link
inside a still-empty gitlink blocks `git submodule update --init`
(SA-0MVTOR53E003IIEQ). Both audit worktrees (execution and merge-gate
integration) materialise the audited commit's declared `ignoreDirtyPaths`
(`shared.worktree_deps.materialise_expected_dirty_paths(worktree, host_root)`, SA-0MX4LVFSZ000G2B9 / SA-0MX4LVKHZ007EPNW)
at the same ordering point — after submodule init, before the root
`node_modules` symlink and build, fail-open with the helper's evidence lines
appended to their evidence; the shared contract is
[worktree-bootstrap.md](worktree-bootstrap.md). For every `.gitmodules` path whose submodule is checked
out in the worktree and whose `node_modules` exists in the host checkout, it
symlinks `<worktree>/<path>/node_modules` to `<host>/<path>/node_modules`
(`core/node_modules` for tce-the-rising's `core` submodule). This mirrors
`implement.py start`'s nested-`node_modules` bootstrap, so a
checkout-relative rot-check — `tests/infra/implement_extension_declaration.test.ts`
asserts that every `ignoreDirtyPaths` entry is materialised in the checkout it
runs in — passes in an audit worktree instead of failing on `core/node_modules`
and having triage file a spurious blocking `test-failure` child. A missing host
path, an uninitialised submodule and an existing worktree entry are all left
alone: the link is best-effort and never overwrites.

**Vendored dependency provisioning + infrastructure classification (SA-0MWQZGZ83001RSO6).**
Both audit worktrees are fresh `origin/dev` checkouts and `node_modules` is
gitignored, so a repo that vendors a pi package under `.pi/packages/<pkg>/` with
its own gitignored `node_modules` resolves its dependency graph in the populated
checkout but not in either worktree. The provisioning contract is therefore
**all** dependency trees, in this order:

1. **Submodules** (`_ensure_worktree_submodules`) — never before this point.
2. **Declared expected-dirty paths** (`materialise_expected_dirty_paths`) —
   link-only from the host checkout, after submodule init; see
   [worktree-bootstrap.md](worktree-bootstrap.md).
3. **Root and vendored `node_modules`** (`_provision_worktree_dependencies(worktree,
   host)`), called by both `_create_execution_worktree` and `_integrate_into_dev`.
   It symlinks the host's root `node_modules` **and** every nested
   `.pi/packages/*/node_modules` the host checkout materialises. The nested
   discovery/symlink logic lives once in `skill/shared/worktree_deps.py`
   (`iter_nested_node_modules`, `ensure_nested_node_modules_symlinks`) and is
   re-exported by `implement.py`, so the implement and audit skills share a
   single provisioner.
3. **Build → test** — the suite now sees the same dependency graph as the
   populated checkout.

The provisioner is **link-only and fail-open**: it never copies, never installs,
never invokes a package manager inside a worktree (SA-0MSGS763C006SM1B), only
links what the host already has, never fabricates a package directory the branch
removed, and skips a candidate inside a declared-but-unpopulated submodule (a
symlink there would block `git submodule update --init`, SA-0MVTOR53E003IIEQ). A
dependency absent from the host is not bootstrapped — the audit stays fail-open
and the failure is not classified as infrastructure (see below).

Even with provisioning, a residual environment failure must never mint a
`test-failure` child. `_run_tests_via_test_skill` therefore partitions failures
**before any triage** (and before any `wl` mutation): `skill/shared/test_infra.py
::classify_infrastructure_failure` classifies a failure as infrastructure only
when the text names a missing module/package (Node `MODULE_NOT_FOUND` /
`ERR_MODULE_NOT_FOUND` / `Cannot find module|package`, Python
`ModuleNotFoundError`, TypeScript `TS2307`), an importer/test path in the text
resolves **inside** the isolated worktree, **and** the named dependency
**exists** in the populated checkout. Suppressed failures are reported in the
`Test skill run completed:` summary and the returned `suppressed_infrastructure`
record, and the run stays red (an infrastructure failure yields **no** green
evidence). The triage helper's own `detect_infrastructure` mirrors the
`detect_phantom` contract — an explicit `infrastructure` flag or the
`missing_dependency_in_worktree` notice code suppresses creation, so no caller
can mint an item from it.

*Rationale.* ContentCreator vendors the pi package `pi-llm-wiki-manual`, whose
gitignored `node_modules` holds `mdast-util-from-markdown`. The audit of
`WL-0MVYZ458V004GRF8` ran its suite in `audit-exec-WL-0MVYZ458V004GRF8`, which
had no vendored tree: three tests in `tests/test_rebuild_wiki_meta.py` failed with
`Cannot find package 'mdast-util-from-markdown'` while passing in the populated
checkout. The failure was correctly excused as unrelated in permissive mode but
still triaged into a high-priority `test-failure` child
(`WL-0MWQXIR2J0001E1A`) whose own "passes on `dev`" AC was unmet, so the audited
epic read "Ready to close: No" and needed producer review to delete the phantom
blocker.

**Tests.** `skill/audit/tests/fixtures/vendored_node_modules_repo.py` builds the
offline ContentCreator shape (bare remote + clone with a gitignored vendored
dependency), and `skill/audit/tests/test_audit_runner_worktree_dependencies.py`
drives the real `_create_execution_worktree` / `_integrate_into_dev` to assert the
dependency resolves inside both worktrees and that an infrastructure failure is
never triaged. `skill/shared/tests/test_worktree_deps.py` and
`skill/shared/tests/test_test_infra.py` pin the provisioner and the detector;
`skill/triage/tests/test_check_or_create_infrastructure.py` pins the triage
suppression.

**Tests (AC4).** `skill/audit/tests/fixtures/contaminated_launch.py` builds an offline, `tmp_path`-only bare-remote fixture: a clean clone at `origin/dev`, and a **dirty** clone carrying one un-pushed commit touching a harness file and six commits behind `origin/dev`, with a tracked git submodule and no `node_modules`. `skill/audit/tests/test_audit_runner_contaminated_launch.py` exercises the production helpers and the `_phase_gate` F3 path: clean is fresh/proceeds, the dirty main checkout is refused before F3, and F3 runs in the execution worktree on a cache miss.

## Acceptance-criteria source: the AC table (SA-0MWY747SX001YBR6)

Acceptance criteria are read **table-first**, not parsed out of the description
prose. `_read_acs_rows()` delegates to the shared reader
`skill/shared/tree_coverage.py::fetch_acceptance_criteria`, so:

- a **migrated store** is read from the worklog `acceptance_criteria` table
  (`wl ac show <id> --json`) and each criterion arrives as an addressable row
  with `status`, `original_text` and `justification`, marked
  `source="table"` (the audit's `AC_TABLE_SOURCE`);
- a store that has **not** run `wl doctor upgrade` (the `ac` command is
  unknown, exits non-zero, returns non-JSON, or reports
  `{"success": false}`) falls back to the `## Acceptance Criteria` prose,
  marked `source="prose"` (`AC_PROSE_SOURCE`). If neither path yields a
  criterion, the historical `"No acceptance criteria defined."` sentinel is
  kept so the zero-AC warning path is unchanged.

The parent's rows are read once in `_phase_fetch_and_cq` (`ctx.ac_rows`) and
child rows are read when each child's verdicts are built. Reading is read-only:
the table is never written to.

**Vocabulary mapping — `modified` ↔ `adjusted`.** The table's published
status vocabulary is `met`, `unmet`, `partial`, `modified`; the audit's verdict
vocabulary is `met`, `unmet`, `partial`, `adjusted`. The two line up
one-for-one except `modified` ↔ `adjusted`, which both mean "implemented with
acceptable variance from the original wording" (`AC_STATUS_TO_VERDICT` /
`_table_status_to_verdict`). A `modified` row is reported under the audit's
`adjusted` verdict, carrying its preserved `original_text` and the
`justification` for the change. That mapping is unchanged by the
verdict-boundary downgrade: a `modified` row with a non-trivial `justification`
stays `adjusted`, while one whose justification is missing or restates its
evidence is downgraded to `partial` exactly like any other unjustified
`adjusted` verdict.

**Reconciliation in the report.** When at least one criterion came from the
table, the `## Acceptance Criteria Status` table gains a `Table status` column.
Criteria with a `modified` status are surfaced under `### Modified criteria
(advisory)` with their original wording and justification. A `met` criterion
is **never** an advisory gap, and `modified`/`adjusted` is acceptable variance;
only `unmet`/`partial` table statuses are advisory gaps
(`_advisory_gap_criteria`, mirrored in the `--json` payload as
`ac_table_reconciliation`).

**Status is advisory (ContextHub decision Q3; the table is delivered by
`WL-0MWXBHODR002ZLJG`).** No skill gates closure on AC status: no verdict is
changed and no closure decision is made from the AC-table status.
`ready_to_close` continues to be computed from the audit verdicts and
code-quality findings, and a `met` table status never overrides a failing
verdict. A prose (un-migrated) report keeps its historical layout byte-for-byte
— the table-status column and the modified-criteria section appear only when
table statuses exist.

## Verdict boundary: one shared constant at five guidance sites (WL-0MXMGGPZC009V7RS AC1)

The audit verdict sits on the pass/fail boundary: `partial` blocks closure,
`adjusted` does not. A criterion whose stated requirement is **not literally
satisfied** while its underlying intent is met takes `partial`; `adjusted` is
permitted only when the audit emits an explicit variance justification for the
difference that goes beyond a restatement of the evidence.

**Single source of truth.** The rule is defined once in
`audit_runner._VERDICT_BOUNDARY_RULE`, built from its two directional clauses
`_VERDICT_BOUNDARY_RULE_PARTIAL` and `_VERDICT_BOUNDARY_RULE_ADJUSTED`. Every
verdict-eliciting prompt interpolates that constant verbatim — no site copies
the prose — and the prompt-contract test
`skill/audit/tests/test_audit_runner_verdict_boundary.py` asserts the fragment
is present at each site, so rewording the rule needs no test edit and dropping
a site fails.

**The five guidance sites** in `skill/audit/scripts/audit_runner.py`:

- `_phase1_review_children_batched` — Phase 1 batched child screen;
- `_phase1_review_child_acs` — Phase 1 per-child screen;
- `_phase1_parent_screening` — Phase 1 parent screen;
- `_run_batch_phase2` — Phase 2 batched deep analysis;
- `_run_phase2_deep_analysis` — Phase 2 parent deep analysis.

The rule is also stated for readers in `skill/audit/SKILL.md` § Report format
→ Verdict guidance.

**Assembler enforcement.** Because guidance still depends on model sampling,
`_downgrade_unjustified_adjusted` rewrites an `adjusted` verdict whose
justification is missing or merely restates its evidence to `partial` before
ready-to-close is computed — see
[Verdict-boundary downgrade](#verdict-boundary-downgrade-wl-0mxmggpzc009v7rs-ac2ac5).

**Advisory re-audit diff.** After a forced or stale re-audit, a criterion whose
verdict moved against the stored audit prints
`Verdict changed vs previous audit:` on stderr and is recorded under
`## Verdict Changes vs Previous Audit` in the report. The diff is advisory only
and never changes `readyToClose`; the freshness gate still short-circuits an
unchanged-content re-audit to the stored report, so the diff appears on the
forced/stale path only.

## Verdict-boundary downgrade (WL-0MXMGGPZC009V7RS AC2/AC5)

The audit's pass/fail boundary is enforced by the assembler rather than left to
model sampling: an `adjusted` verdict without a real variance justification is
rewritten to `partial` before `Ready to close` is computed, so it blocks
closure. `_downgrade_unjustified_adjusted` (with `_downgrade_child_ac_results`
for nested child rows) is pure and deterministic: it returns marked copies
(`verdict: "partial"`, `downgraded_from: "adjusted"`) and never mutates its
input.

**Predicate.** For a table-sourced row (`table_status == "modified"` or a
`justification` key is present), the justification is the candidate and is
compared against the row's `evidence`; for a prompt-sourced verdict, the
`evidence` field is the candidate. The verdict stands only when the candidate,
after stripping `file:line` citations, punctuation and case, is non-empty, does
not merely restate the evidence, and does not echo the criterion text.
Anything else — a missing or citation-only justification, or one that restates
the evidence — downgrades to `partial` with `downgraded_from: "adjusted"` so
the report can state the downgrade. An `adjusted` verdict whose justification
stands remains acceptable variance and does **not** block closure.

**Where it runs (before closure).** The downgrade is applied at the top of
each assembler, before its ready-to-close computation:

- `_assemble_issue_report` — the parent markdown report (parent and child AC
  rows, via `_downgrade_child_ac_results`);
- `_assemble_child_audit_report` — the child markdown report;
- `_build_issue_json` — the `--json` payload (parent and child rows), so the
  JSON `readyToClose` agrees with the markdown reports.

**Report evidence.** A downgraded row stays visible in `## Variance Decisions`
with Status `downgraded to partial` and the justification
`downgraded to partial — no variance justification beyond the evidence`; its
`## Acceptance Criteria Status` verdict reads `partial`. The section appears
whenever a parent or child criterion is `adjusted` or was downgraded from one.
A `modified` table row keeps its `adjusted` mapping and is subject to the same
predicate: a missing or evidence-restating justification downgrades it exactly
like any other unjustified `adjusted` verdict.

## Key-file/manifest evidence rule and AC verifiability lint (SA-0MY1K5AP50053DHL)

The audit verdict must judge the **behaviour** a criterion describes, not the
presence or modification of a listed file. An unchanged Key File is not by
itself evidence that a behavioural criterion is `partial`: the evidence may
live elsewhere in the accepted file scope. The rule is defined once in
`audit_runner._KEY_FILE_EVIDENCE_RULE` and interpolated verbatim into every
verdict-eliciting prompt that carries a FILE SCOPE manifest —
`_phase1_review_children_batched`, `_phase1_review_child_acs`,
`_phase1_parent_screening`, `_run_batch_phase2`,
`_run_phase2_deep_analysis` and `_deep_analyze_child` — and stated in
`skill/audit/SKILL.md` § Verdict guidance. The prompt-contract test
`skill/audit/tests/test_audit_runner_key_file_evidence.py` asserts the constant
appears at each site, so a future edit cannot silently drop it from one phase.
Verdict vocabulary and ready-to-close semantics are unchanged: `partial` still
blocks, but only when the behaviour itself is missing or unverified.

**AC verifiability lint at audit time.** Acceptance criteria written as bare
paths, retired-symbol requirements or red-first phrasing are wording artefacts,
not observable behaviour. The advisory, read-only lint
`skill/shared/ac_verifiability.py` flags them
(`bare-path`, `retired-symbol`, `red-first`) and is run at re-audit time:

```bash
python3 skill/shared/ac_verifiability.py --work-item-id <id> --json
```

Findings never change the verdict vocabulary or gate closure (exit 0 by
default; `--fail-on-findings` opts into exit 1). Judge the underlying
behavioural intent where it is clear, and treat red-first/test-first evidence
as a recorded comment rather than a post-hoc observable criterion (see the
[plan reference](plan-skill-reference.md#verifiable-acceptance-criteria-sa-0my1k5ap50053dhl)).

## Freshness Gate

Short-circuits item-level audits when a recent, valid audit exists to avoid unnecessary model calls.

### Behaviour

1. **Content-based gate (primary, SA-0MSKB6US1009CNHT):** each audit captures a content fingerprint from the **work item's own data only** — a sha256 over a canonical JSON payload (``sort_keys=True``, then sha256 hex of the serialised payload) — and embeds it in the persisted report as a **versioned** metadata line: ``Audit content fingerprint (v<schema>): <sha256hex>`` (SA-0MVIDI8E00063OOP, superseding the per-touched-path formula of SA-0MSPZDALB000S18P). Two payload schemas are accepted during the lockstep transition (SA-0MX1TWA02003XA6F), spelled as the **accepted-schema set** ``{2, 3}`` (``_AUDIT_CONTENT_FINGERPRINT_SCHEMAS``):

   - **schema 2** (retained; no longer emitted by a fresh audit): ``{"schema": 2, "title_hash": <sha256(title)>, "description_hash": <sha256(description)>}``.
   - **schema 3** (newest; the default a fresh audit declares, ``_AUDIT_CONTENT_FINGERPRINT_SCHEMA = 3``): the schema-2 payload plus ``"acceptance_criteria"`` — the item's acceptance-criteria rows in ``position`` order, each hashed as exactly ``{id, position, text, status}`` (``original_text``/``justification`` on a ``modified`` row are metadata and are NOT hashed).

   The accepted set is a **set, not a single value**, because it lets the two repositories ship the schema-2 → schema-3 transition in either order: a stored audit declaring either schema is validated with **that** schema's formula (never a mismatched comparison), and ContextHub's ``python3 -c`` probe consumes the JSON-serialisable forms (``sorted(_AUDIT_CONTENT_FINGERPRINT_SCHEMAS)`` → ``[2, 3]`` and the ``AUDIT_CONTENT_FINGERPRINT_PREFIXES`` dict), so neither repository's release order can wedge the other's gates. A declaration outside the set is rejected (fail-stale). **Schema 2 is retained only until ContextHub ships its schema-3 reader and is dropped by a later work item** — do not remove it from the set ahead of that. Both marker versions are accepted on read: ``Audit content fingerprint (v2): <hex>`` and ``Audit content fingerprint (v3): <hex>`` (``AUDIT_CONTENT_FINGERPRINT_PREFIXES``), while ``AUDIT_CONTENT_FINGERPRINT_PREFIX`` tracks the newest accepted schema for freshly emitted lines. When ContextHub's schema-3 landing differs, follow the reconcile procedure in [Cross-repo byte parity](#cross-repo-byte-parity-sa-0mx1ur45p0052nan). The description already contains the acceptance criteria and the Key Files section, so both are covered by ``description_hash``; schema 3 additionally pins the AC rows and their statuses. The computation performs **zero git invocations** — it never calls the touched-file resolvers or any ``git`` subprocess — and no comment-derived input and no repository state are hashed. Re-auditing an item whose title and description are unchanged returns the existing report in seconds instead of re-running the pipeline. **Only a change to this item's own data invalidates freshness:** unrelated commits, working-tree churn, changes to files the item touched, comments (``wl comment add`` bumps ``updatedAt`` but not the fingerprint) and lifecycle-field changes never do.
2. **Time gate (floor — legacy fallback):** audits persisted **without** a versioned (``v2``/``v3``) fingerprint — legacy reports carrying the unversioned ``Audit content fingerprint: <hex>`` line (deliberately ignored: their fingerprints were computed with superseded formulas and cannot be recomputed) or no fingerprint line at all — fall back to the 60s timestamp gate: compare ``auditedAt`` against ``updatedAt + 60s`` (plus the 30 s persistence-write tolerance, SA-0MTHC710X003ORZM). The fallback is deliberate fail-open: legacy reports are never turned into a silent mass re-audit wave by the version change itself.
3. **Scope component (additive, outside the digest — WL-0MXMR0X9S002BMLC):** a stored audit is fresh only when the repository recorded in its persisted report is the repository the gate is now evaluating; the component is evaluated after the item-data comparison matches and is outside the content fingerprint. See *Scope component* below.
4. If fresh: prints ``Skipping: audit still fresh`` + existing report, exits code 0 **without** status lifecycle.
5. If stale or error: falls through to normal full audit.
6. ``--force`` bypasses the gate — both for the item being audited and, on a parent run, for child verdict reuse (LP-0MSQ32MF200675AR): ``--force`` re-audits every child instead of reusing stored verdicts.

**Fail-open:** `_compute_content_fingerprint` returns ``None`` — and the pipeline re-runs — only when the work item cannot be fetched (``wl show`` failure) or the payload cannot be built (a garbage title/description still yields a deterministic hash). The gate is deliberately **fail-stale, never fail-fresh**: being stale is only wasteful, while being fresh when the work item's own data (or its audit scope) changed is a correctness bug.

### Scope component — recorded audit scope participates in freshness (WL-0MXMR0X9S002BMLC)

The content fingerprint hashes **only the item's own data**, so it cannot see that an
audit's scope changed: the same item data hashes identically whether the evidence came
from the owning repository or from an unrelated checkout. The scope component closes
that gap as a separate, **additive** test. When a caller supplies a `current_scope` —
the already-resolved per-audit root the run is evaluating (`--code-root` /
`AUDIT_CODE_ROOT` included) — a stored report is fresh only when the repository
recorded in its persisted report is the same repository.

- **Why it sits outside the digest.** Folding scope into the content fingerprint would
  need a schema bump and a lockstep ContextHub change (the cross-repo byte-parity test
  pins the digest). Keeping scope additive preserves the digest's zero-git,
  item-data-only property and the intra-repo freshness contract: unrelated commits,
  working-tree churn, changes to touched files, comments and lifecycle changes still
  never invalidate a fresh report. The scope comparison is evaluated **only after**
  the item-data comparison matched, so the fingerprint itself issues zero git calls.
- **Recorded scope.** Report assembly emits the `## Audit Scope` block and
  `_actually_read_attestation` records `Git top-level:`; `_extract_recorded_audit_scope`
  reads that value back (only a line *inside* the section counts). A missing block
  (legacy report), an unparseable block, an empty value or the `<unavailable>` marker
  all read as "not recorded" (`None`).
- **Repository-identity normalisation and worktree parity.** `_same_audit_scope`
  compares the recorded top-level with the current root by **repository identity**
  (`git rev-parse --git-common-dir` via `_same_git_repository`), never by a raw
  `--show-toplevel` string. An audit launched from an implement worktree
  (`<root>/.worklog/worktrees/…`) records the *worktree's* top-level — a different
  path from the main checkout, yet the same repository — so a string comparison would
  mark that honest audit stale and break the "seconds, not minutes" reuse path for
  worktree sessions. Identity accepts the main checkout and any of its worktrees in
  both directions, while two unrelated checkouts (e.g. ContextHub vs SorraAgents)
  compare unequal. Every unusable input — no recorded scope, a non-absolute or marker
  value, a vanished root, a git failure — returns `False` (fail stale, never fail
  fresh).
- **Fail-safe rules.** From `_audit_scope_stale_reason`:
  - no usable recorded scope ⇒ stale with the reason `stored audit scope not recorded`
    (`AUDIT_SCOPE_NOT_RECORDED_REASON`);
  - the recorded scope names a different repository ⇒ stale with the reason
    `audit scope changed: recorded <stored> (current scope: <current>)`
    (`AUDIT_SCOPE_CHANGED_PREFIX`) naming both sides;
  - no current scope can be determined at all (probe, no explicit code root and no
    owning root) ⇒ `audit scope could not be determined`
    (`AUDIT_SCOPE_UNDETERMINED_REASON`).

  A scope mismatch, an unrecorded/`<unavailable>` scope and any git failure all
  resolve to stale; the component never fails fresh. Omitting `current_scope` (the
  direct-call default) skips the component and keeps the item-data-only meaning.
- **Pre-F3 ordering (WL-0MXMR0YMH0051QMK).** `_phase_gate` calls the read-only
  `_stored_audit_scope_precheck` before the green-run/F3 suite resolution: one
  `wl audit-show` and at most two local `git rev-parse --git-common-dir` queries, no
  execution and no persistence. A non-`None` reason means the gate will not reuse the
  stored report, so the suite resolution is skipped and the run re-screens in the same
  invocation; the diagnostic names the gate's own reason
  (`Audit scope pre-check: <reason>. Skipping the F3 suite resolution — the stored
  audit is not reused and this run re-screens against <current>.`). The decision is
  still the gate's: `_check_audit_freshness` receives the resolved `current_scope`, so
  it can never reprint another repository's report. Scope boundary (deliberate): the
  pre-check and the gate's `current_scope` are only active when the run carries an
  **explicit** code root (`--code-root` / `AUDIT_CODE_ROOT`) — the scope-correction
  scenario the component exists for. A run with no explicit code root keeps the
  item-data-only meaning (the cross-repo default-scope work is WL-0MXMGGFT900783BE);
  `--force` never consults the gate.
- **One-time re-audit wave (expected behaviour).** Stored reports that predate the
  `## Audit Scope` block (or record `<unavailable>`) fail the scope component once and
  are re-audited; the re-audit persists a report that records `Git top-level:`, so the
  wave is **bounded** (one re-audit per legacy report) and **self-healing on the next
  audit**. There is **no config escape hatch**: no env var or flag disables the scope
  component, and `--force` remains the only bypass (it bypasses the whole gate, not
  the component).
- **Probe contract.** The read-only `check-freshness` probe accepts ``--code-root DIR``
  with the ``AUDIT_CODE_ROOT`` env fallback and derives the same scope through the
  shared `_resolve_audit_scope_root` helper when none is supplied — the owning-project
  root, or the launch checkout when it is a checkout of the same git repository (see
  *Read-only probe* below). It reports the gate's own reason on a scope mismatch, a
  not-recorded scope or an undeterminable scope, always prints one JSON object and
  always exits 0.

**Gate evaluation points, in order (`_phase_gate` → `_check_audit_freshness`):**

1. **Scope resolution and pre-check** (explicit code root only): `_resolve_audit_scope_root`
   resolves the current scope; `_stored_audit_scope_precheck` compares the stored
   report's recorded scope before the green-run/F3 suite resolution.
2. **Item-data comparison:** the content fingerprint (schema 2 or 3, validated with the
   stored report's declared schema) — or the legacy 60 s time gate when the report
   carries no versioned fingerprint.
3. **Mode-strength guard:** a strict run never reuses a permissive `Yes`; a permissive
   run may reuse a strict `Yes`.
4. **Scope component:** the recorded scope must name the same repository (repository
   identity) — unrecorded or different ⇒ stale.
5. **Pending-screens suppression** (`cmd_issue`): outstanding in-main-slot child
   screens suppress the fresh skip.

**Persist-time recomputation + one-row-read prefetch (SA-0MX1UQUII001SXTX).** Schema 3 hashes each acceptance-criterion's ``status``, so a criterion-status write between the Phase 1 fingerprint capture and the persist would leave the freshly persisted digest stale forever — every re-audit would re-read the table, never match, and loop. Two mechanisms keep the persisted value trustworthy:

- **One row read per audit (prefetch):** `_phase_fetch_and_cq` prefetches the raw AC rows once (`_prefetch_ac_rows`) and threads them via the `acceptance_criteria=` parameter into every schema-3 fingerprint computation (Phase 1 capture, the remediation loop's re-hash, the persist-time recompute's siblings) and into the advisory/verdict normalisation (`_read_acs_rows` `raw_rows=`), so the ~10 fingerprint call sites spawn zero extra `wl ac show` subprocesses.
- **Persist-time recompute:** `_phase_report` recomputes the fingerprint from a FRESH row read immediately before the report is persisted — after any AC-status reconciliation writes — so the stored digest matches the table the freshness gate re-reads. The same fresh value is used for the producer-review metadata and the dry-run freshness refresh (`audit-set --fingerprint`).
- **Fail open:** an unreadable row set yields ``None`` (no fingerprint line is stored; the content gate stays silent and the pipeline re-runs) — never a digest over a partial row set that could falsely read fresh.

**AC status is hashed but stays advisory.** Schema 3 pins each acceptance-criterion's ``status``, so a status write invalidates freshness. That is a freshness signal only: the AC ``status`` column remains **advisory** and **never gates closure** — closure is decided by the audit verdict, not by per-criterion status.

### Pending-screens exception — the gate never marks outstanding child screens fresh (SA-0MVSTZ71J001P67S D1)

A content-fresh report is **not** automatically a final verdict: a report whose own header says `Child screens pending: N (main-slot)` describes an **incomplete** audit, yet servicing the emitted screens never changes the parent's title/description — so the fingerprint alone would keep such an item clamped forever (production: `LP-0MVLNBCTN0084MT0`, where the documented re-run printed `Skipping: audit still fresh — Ready to close: No`).

The decision to honour the gate therefore lives in `cmd_issue`, not in `_check_audit_freshness`: after the gate returns a report, `cmd_issue` reads the resumable signal via `_read_pending_screens_signal(issue_id, owning_root, ctx.explicit_checkpoint_dir)` — the same directory resolution as the checkpoint store (`--checkpoint-dir` > `AUDIT_CHECKPOINT_DIR`). **While it names any child, the short-circuit is suppressed**: the runner prints

```
Freshness gate bypassed: N child screen(s) still pending main-slot review (<ids>) — a report with outstanding child screens is not a final verdict; resuming the audit pipeline.
```

to stderr and falls through to the pipeline so the checkpoint resume / Phase 1 child-verdict pre-pass can collect the serviced child audits (see the child-audit execution contract below). Consequences:

- `_check_audit_freshness` itself is unchanged (its read-only `check-freshness` probe keeps reporting the content verdict); only the caller's decision to treat that verdict as terminal changes.
- `--force` behaviour is unchanged — it never consults the gate.
- `--no-checkpoint` reads no signal, so its behaviour is byte-identical to before.
- A `--do-not-persist` run cannot re-publish "fresh" for such an item: the short-circuit that would print/persist that verdict is never taken while the signal exists.
- Once every serviced child is collected the pending list empties and `_write_pending_screens_signal([])` deletes the file, so the next run is gated on content again.

**Migration note — one-time re-audit of legacy in-review items.** A legacy (fingerprint-less) audit whose work item's ``updatedAt`` moved after the audit (e.g. a comment was added, or the status was advanced to ``in_review``) fails the time gate once and gets a full re-audit. That re-audit persists a **schema-3** fingerprint (``AUDIT_CONTENT_FINGERPRINT_SCHEMA = 3``, the newest accepted schema), so the item is thereafter gated on item data only and never re-audits for timestamp churn again. **Only one re-audit per legacy item is expected at migration** — the wave is bounded by the content-scoped fingerprint: once re-persisted the item never re-audits for a timestamp alone. The consequence to expect: **a legacy re-audit can block on the pre-flight full-suite cache gate** — exactly the failure seen on SA-0MSN04X2S006ONH0, where a verified item stuck in review was re-audited and blocked because no green full-suite run existed at HEAD. Remediation is unchanged: run the full suite once at the audited commit (``/skill:test`` or ``run_tests.py --force``) to populate the cache, or attest with ``--green-run HEAD``; a cache miss auto-executes the suite (F3) rather than hard-blocking.

**Trade-off (producer decision SA-C0MVIAGIQU003WW4P):** dropping the per-path components (committed blob hashes and working-tree state) means a stored audit **may reference code that changed under it** — the protection deliberately added by SA-0MSL1YXG7004F2BZ and SA-0MSPZDALB000S18P is removed by producer decision. That is the accepted price of never re-auditing an item whose own data is unchanged: re-audit remains available explicitly via ``--force`` (or by editing the item's description/ACs), and the item-data-only rule is the strict interpretation of "an audit is invalidated only by a change to this work item's data after the audit was created". The gate is correspondingly cheap: one ``wl show``, plus at most one local ``git rev-parse --git-common-dir`` query per side for the additive scope component — no touched-path probing, so its cost does not scale with the number of touched paths.

Configuration (in ``./scripts/audit_runner.py``): ``AUDIT_FRESHNESS_BUFFER_SECONDS = 60`` (the legacy time-gate floor); the accepted-schema set ``AUDIT_CONTENT_FINGERPRINT_SCHEMAS = frozenset({2, 3})``; the newest schema ``AUDIT_CONTENT_FINGERPRINT_SCHEMA = 3``; and both marker prefixes ``AUDIT_CONTENT_FINGERPRINT_PREFIXES = {2: "Audit content fingerprint (v2): ", 3: "Audit content fingerprint (v3): "}``, with ``AUDIT_CONTENT_FINGERPRINT_PREFIX`` resolving to the newest (``(v3)``) for freshly emitted lines.

```
Skipping: audit still fresh
<existing rawOutput>
```

No status lifecycle transitions occur, and no persistence is performed. An explicit ``Ready to close: No`` verdict in the stored report is returned verbatim — it is never masked by a freshness skip.

### Read-only probe: ``check-freshness`` (SA-0MUOO5W8J001DYTI)

Read-only consumers (e.g. the ship release gates) can query this freshness gate
**without running an audit** via a dedicated subcommand:

```bash
python3 skill/audit/scripts/audit_runner.py check-freshness <id> --json
```

It prints one JSON object and always exits 0:

```json
{"workItemId": "<id>", "fresh": true, "hasFingerprint": true, "auditedAt": "...", "reason": "content fingerprint unchanged"}
```

``fresh`` is the same verdict :func:`_check_audit_freshness` computes (content
fingerprint first, then the additive recorded-scope component, or the legacy time
gate for fingerprint-less reports). It performs no status lifecycle
transition, persists nothing, launches no ``pi`` call, and does not acquire the
host audit slot. The shape is fixed at ``{workItemId, fresh, hasFingerprint,
auditedAt, reason}``: ``hasFingerprint`` is true for a stored report carrying
either accepted marker version (``(v2)`` or ``(v3)``); a declaration outside
the accepted-schema set ``{2, 3}`` leaves it false and reports the reason
``declared fingerprint schema unsupported`` (fail-stale). A lookup failure is
reported as ``fresh: false`` with a ``freshness check failed: ...`` reason so
callers fail open to the conservative time gate. This lets the ship gates
treat a time-stale but content-unchanged audit as fresh instead of spending
the release window re-auditing it.

The ``--json`` flag is **accepted for compatibility** (SA-0MVTU2268007BBYO):
the probe always prints a single JSON object, so the flag is parsed but has no
effect on the output. It exists because the ship gates
(``queryContentFreshness()``) and the documentation already invoke
``check-freshness <id> --json`` — accepting it keeps the CLI in sync with its
callers instead of failing with ``unrecognised arguments: --json``.

**Scope-aware verdict (WL-0MXMR0ZK800463B6).** The probe reaches the same
scope-aware conclusion as the auditing path. It accepts ``--code-root DIR``
(help documented on the subparser) with the ``AUDIT_CODE_ROOT`` env fallback,
and derives the current scope through the shared ``_resolve_audit_scope_root``
helper when no code root is supplied — the owning-project root, or the launch
checkout when it is a checkout of the same git repository — so the probe and
the auditing path resolve the same scope for the same inputs. The resolved
scope is handed to ``_check_audit_freshness`` as ``current_scope``:

- ``fresh: true`` only when the content fingerprint (or legacy time gate)
  **and** the recorded scope both match; the recorded scope is compared by
  **repository identity** (``git rev-parse --git-common-dir``), so a worktree
  and its main checkout are the same scope.
- On a scope mismatch the probe reports ``fresh: false`` with the gate's own
  reason naming both the recorded and the current repository
  (``audit scope changed: recorded <stored> (current scope: <current>)``).
- A stored report that records no usable scope (legacy report, or an
  ``<unavailable>`` top-level) is stale with
  ``stored audit scope not recorded`` — an unprovable scope never reads fresh.
- If no current scope can be resolved at all, the probe reports
  ``fresh: false`` with ``audit scope could not be determined``.

Every failure mode (git failure, vanished code root, ``wl`` failure, bad JSON)
is swallowed into ``fresh: false`` inside the JSON contract — the probe never
raises and always exits 0. The ship gate's ``queryContentFreshness()`` keeps
invoking ``check-freshness <id> --json`` with no code-root argument; it stays
fail-safe (a cross-repo item reads stale and the gate falls back to the
conservative time gate) until the follow-up plumbs a code root from the
release gate.

**Child verdict reuse uses the same content gate (primary):** the content-based fingerprint gate is the PRIMARY freshness test for child verdict reuse in parent audits, not just item-level audits (LP-0MSQ32MF200675AR). Children use the **same simplified item-data-only fingerprint**: a child whose stored audit carries an unchanged content fingerprint (either accepted schema) AND a parseable verdict is reused — its persisted AC verdict table appears in the parent report (with a ``Child verdict reused from <auditedAt> — content unchanged, no fresh audit performed.`` marker) and NO pi calls are issued for that child — no child Phase 1 screening, no child Phase 2 deep/batch entry. A **session-persisted** `wl audit-set --audit-file` report carries no embedded fingerprint line but stores the child's schema-2 digest in the audit **record**; `_resolve_stored_content_fingerprint` uses that record digest as an additive fallback, so such verdicts are reused too (SA-0MWWE4XQ8005WM3C). The time gate remains the legacy floor for fully fingerprint-less child reports. ``--force`` bypasses child reuse exactly as it bypasses the item-level gate.

### Cross-repo byte parity (SA-0MX1UR45P0052NAN)

ContextHub re-implements this digest in ``src/audit-fingerprint.ts``
(``computeContentFingerprint`` + ``canonicalJson``), and its own parity test
fails on schema skew. The SorraAgents counterpart is
``skill/audit/tests/test_audit_runner_fingerprint_parity.py``, which proves
executably that the two implementations agree byte for byte for the shared
non-ASCII fixture ``skill/audit/tests/fixtures/audit-fingerprint-schema3.json``
(delivered by SA-0MX1UQJQ1007PEST):

- The fixture is hashed by **both** sides for the same payload, and the two
digests are asserted **equal** — a mismatch is a hard assertion naming both
digests and the recorded expected bytes, never a skip.
- A **deliberately perturbed** fixture (a criterion's text gains a character)
  is asserted to diverge from the recorded bytes on both sides, so the
  comparison cannot pass vacuously. This half runs in-process over the Python
  implementation and therefore never skips on a CI image without ContextHub.
- A **known-answer** case feeds the fixture-exact payload to ContextHub's
  ``canonicalJson``/``sha256Hex`` and pins the recorded
  ``expected_canonical_json``/``expected_sha256``, catching JS-side
  ``ensure_ascii``/separator drift. Its companion pins ContextHub's shipped
  **legacy** (v2) ``computeContentFingerprint`` with an explicit
  ``schema: 2``: ContextHub's shipped default schema advanced to 3 when
  ``WL-0MWXJH6GF004A7KF`` landed, so an unpinned call would silently start
  comparing schema 3 against Python's schema-2 digest.
- A second **known-answer** pins ContextHub's **shipped default** entry point —
  ``computeContentFingerprint`` called with the fixture payload (ordered AC
  rows) and **no** ``schema`` argument — against the Python schema-3 digest
  and the fixture's ``expected_sha256``, and asserts the advertised
  default-schema constant is 3. A perturbed AC row is asserted to diverge, so
  a future default bump (e.g. to 4) turns this test red instead of silently
  comparing a different formula.
- The **probe contract** ContextHub consumes is asserted: the accepted schema
  set ``sorted(_AUDIT_CONTENT_FINGERPRINT_SCHEMAS)`` is serialisable from
  ``python3 -c`` (``[2, 3]``), and ``_compute_content_fingerprint`` still
  accepts ``work_item=`` plus the new ``acceptance_criteria=``.

**Skip vs fail.** Node 22 cannot ``import`` a ``.ts`` file (``ERR_NO_TYPESCRIPT``),
so the live comparison needs one of ContextHub's own execution surfaces: the
compiled ``dist/audit-fingerprint.js`` (run with ``node``) or the TypeScript
source (run with the repo's ``tsx``); discovery lives in
``audit.tests.wl_helpers.discover_context_hub`` (``$CONTEXTHUB_DIR`` →
``~/projects/ContextHub``). The test skips **only** when the repository, a
compiled build/``tsx``, or ``node`` is genuinely unavailable — and the skip
reason names the missing surface. Whenever the implementation is reachable it
is exercised and a mismatch fails loudly. The fixture digest is the durable
contract; ContextHub's schema-3 landing (``WL-0MWXJH6GF004A7KF``) is in — its
shipped default schema is 3 — so the two known-answers pin the legacy
(``schema: 2``) and the default formulas separately. A future default bump
must update the shipped-default known-answer (and re-record the fixture bytes
when the formula changes) per the reconcile procedure below; until then that
test is red by design — the intended signal, not a silent skew.

**Reconciling a ContextHub payload change.** When a future default bump moves
ContextHub's fingerprint schema, or the key set or key order changes, or the
two repos disagree on the digest:

1. **Locate the owning file per side of the contract.** The shared payload
   *shape* (title, description, ordered ``{id, position, text, status}`` rows)
   is recorded in ``skill/audit/tests/fixtures/audit-fingerprint-schema3.json``;
   the Python *bytes* are produced in
   ``skill/audit/scripts/audit_runner.py::_compute_content_fingerprint``
   (``json.dumps(payload, sort_keys=True)`` — recursive key sort,
   ``ensure_ascii=True``, ``, ``/``: `` separators); the TypeScript *bytes* are
   produced in ContextHub ``src/audit-fingerprint.ts::computeContentFingerprint``
   (schema) and its ``canonicalJson`` helper (serialisation).
2. **Reconcile key set and order** on both sides. Under schema 3 the payload
   is ``{schema, title_hash, description_hash, acceptance_criteria}``; each row
   hashes exactly ``{id, position, text, status}`` (``original_text`` /
   ``justification`` on a ``modified`` row are metadata and are NOT hashed).
   ``sort_keys`` sorts object keys; the ``acceptance_criteria`` array order is
   the row ``position`` order and is significant.
3. **Re-record the fixture bytes.** Compute the canonical JSON with
   ``json.dumps(payload, sort_keys=True)`` and the sha256 of its UTF-8 bytes;
   write them to ``expected_canonical_json`` and ``expected_sha256`` in
   ``audit-fingerprint-schema3.json``. Do not hand-edit the escaped bytes —
   regenerate them so ``ensure_ascii`` escaping stays exact.
4. **Re-run** ``test_audit_runner_fingerprint_parity.py`` — the parity,
   perturbed-fixture and known-answer cases must all pass together; a
   one-sided edit leaves the cross-repo assertion red, which is the signal
   that only one side moved.

## Test-failure modes — strict and permissive (SA-0MW0JJ36Z000AF57)

Full contract for the `--strict` / `AUDIT_STRICT` audit mode. Summary in
[`skill/audit/SKILL.md`](../../skill/audit/SKILL.md#test-failure-modes).

### Mode resolution and default (AC1)

Precedence **`--strict`/`--no-strict` flag > `AUDIT_STRICT` env > permissive
default**, resolved once in `cmd_issue` into `_AuditContext.strict` /
`.strict_source` (`"flag"`/`"env"`/`"default"`). Truthy env values are
`1`/`true`/`yes`/`on`; any other non-empty value forces permissive. Both
`issue` and `batch` accept the flags.

### Verdict: `_evaluate_red_suite` (AC2/AC3)

A single helper consumes a red suite in both the F3 auto-execution path
(`_run_tests_via_test_skill`) and the Phase 1 merge gate (`_integrate_into_dev`):

- **strict** → every failure blocks; the verdict matches today byte-for-byte.
- **permissive** → only *unrelated unit* failures are excused; integration,
  affected and unresolved-inconclusive failures block (fail closed). The
  merge gate uses the pre-integration `origin/dev` sha as the baseline, so a
  failure that reproduces there is pre-existing and unrelated.

An excused red run injects the `EXCUSED-RED SUITE` prompt block analogous to
the GREEN-RUN blocks so execution-dependent ACs may be marked `met`.

### Classification (AC4)

`_classify_test_failure_scope(failure)` → `unit` / `integration` by path
convention, matched case-insensitively against the POSIX failure path:

| Pattern | Class |
|---|---|
| `tests/integration/**`, `tests/e2e/**`, `tests/manual/**` | integration |
| `**/*_e2e*`, `**/*integration*` | integration |
| everything else | unit |
| unclassifiable path | **integration** (fail closed) |

### Relatedness (AC4)

`_failure_relatedness(failure, touched_files, key_files, project_root)` →
`affected` / `unrelated` / `inconclusive`. Deterministic mapping first:

1. a changed **shared test-infrastructure** file (`conftest.py`,
   `tests/helpers/**`, `tests/fixtures/**`, `tests/support/**`) → *affected*;
2. the failing test file is itself a changed file → *affected*;
3. a changed source module the test imports → *affected*;
4. otherwise *inconclusive*.

Only inconclusive failures reach `_baseline_unrelated`, which re-runs **just
those failures** in a scratch worktree (`git worktree add --detach`) at the
pre-change commit (`_resolve_baseline_commit` = `git merge-base HEAD
origin/dev`):

- fails identically at baseline → **unrelated** (excused);
- passes at baseline → **affected** (the change broke it);
- baseline cannot run → **affected** (fail closed).

Execution goes through `paced_runner()` and stands down under
`LIVE_REPO_GUARD_ACTIVE`, so nested suite runs cannot recurse. Any git/exec
error degrades to *affected* — never a crash (Never-block F4).

### Persistence (AC5/AC7)

The report gains a `Test failure mode: <mode> (source: <src>)` metadata line
and a `## Test Failure Mode` section (table of scope/relatedness/blocking +
evidence, plus the baseline commit used). The `--json` payload carries
`test_failure_mode: {mode, strict, source, evaluation}`. The freshness gate
compares mode strength: strict never reuses a permissive pass; permissive may
reuse a strict pass (legacy/mode-less reports are treated as permissive).

### Cached-red handling

In permissive mode a `red` cached full-suite entry is classified from the
cached output rather than accepted as blocking-by-default; if the cached
output yields no parseable failure records the runner executes the suite as on
a miss. Strict mode keeps today's cached-red behaviour unchanged.

**Tree-first red diagnostics (SA-0MWL8PX1Y004H3A8).** The red-diagnostics
lookup (`_cached_red_failures`) consults the same cache namespace the dev-push
gate writes to: it resolves the audited `HEAD`'s tree SHA (`_resolve_audited_tree`,
`git rev-parse HEAD^{tree}`, mirroring `implement.py`'s `_resolve_commit_tree`)
and queries each full-suite command tree-first
(`query_cached(..., fingerprint=<tree>, fingerprint_kind="tree")`), falling
back to the historical loose-worktree query only on a tree miss (legacy
entries). A tree verdict for a *different* tree is never attributed to the
audited `HEAD` (the cache key is the exact fingerprint). An unresolvable tree
(repository HEAD missing, corrupt object, detached or git-subprocess failure)
is fail-soft: the loose query runs only, and no failure is fabricated. Every
returned failure record records machine-readable provenance —
`fingerprint_kind` (`"tree"` or `"worktree"`), plus `tree` when tree-keyed —
so a reused gate verdict is distinguishable from a loose-key entry. The
changed-scope rule still applies: a `scope != "full"` entry is never red
diagnostics (SA-0MT6CEO700058ZEN). `_cached_red_evaluation` consumes these
records through the one lookup path; there is no second cache query.

`query_cached()`'s worktree-only default is unchanged — tree-first is
explicitly opt-in by the red-diagnostics caller, never a change to the cache
contract (`skill/test_cache.py` is unmodified).

### Excused failures are still triaged (AC5)

Triage into critical `test-failure` work items is unchanged and runs for
excused failures exactly as for blocking ones (same dedup + cap semantics).

### Caller matrix (AC6)

| Caller | Mode |
|---|---|
| `ship` — `check-audit-gate.js`, `check-final-validation.js`, `refresh-audits.js`, surfaced manual commands | `--strict` |
| interactive/agent `/skill:audit`, `batch` | permissive (default) unless `--strict`/`AUDIT_STRICT` |
| dev-push pre-push full-suite gate | unchanged (permissive never weakens it) |

## Producer-review flag lifecycle (SA-0MVR9B1UH002BUST, Option B+)

`needsProducerReview` is a bare boolean, so it cannot answer *"was this
reviewed?"*. This section defines exactly when the audit runner writes it.

### Truth table

The rule (SA-0MWJ8WGQD0073MG1 AC1/AC3): `needsProducerReview` is set **only**
when the audit failed for any reason, or the audited content/code changed since
the last producer review. A passing re-audit of unchanged work — including
during a release — never sets it.

| Verdict | Item | Review signal | `needsProducerReview` after the run |
|---|---|---|---|
| `Yes` | top-level | prior passing audit whose content fingerprint AND implementation-evidence fingerprint == current, flag `false` | **preserved** (writes no flag) |
| `Yes` | top-level | only medium/low candidate false positives already tracked by a live chore or accepted by a waiver, and this run created no new chore | **untouched** (SA-0MVZNECSD005XB42 AC2) |
| `Yes` | top-level | the item is itself an audit-generated candidate-false-positive tracker chore | **untouched** (SA-0MVZNECSD005XB42 AC4) |
| `Yes` | top-level | never reviewed / prior audit not passing / content or implementation evidence changed / signal unavailable / new tracking chore created this run / `uncertain` finding present | **`yes`** |
| `No` | top-level, independent | either | **`yes`** |
| `No` | top-level, cascade-demotion-suppressed | either | **untouched** (producer decision Q2) |
| `No` | child (has a parent) | either | **untouched** (SA-0MSSVKYEW008PJ9H) |
| `Yes` | top-level, ship-triggered (`--ship-triggered`) | unchanged work: prior passing audit with the same content AND implementation-evidence fingerprints, **or** never reviewed (no review baseline) | **untouched** — reason "ship-triggered audit - flag untouched" (SA-0MW92TODX00064XQ; SA-0MWJ8WGQD0073MG1 AC1) |
| `Yes` | top-level, ship-triggered | content or implementation evidence changed since the last review | **`yes`** — the marker never swallows the change signal (SA-0MWJ8WGQD0073MG1 AC3) |
| `No` | top-level, ship-triggered | either (unless cascade-demotion-suppressed) | **`yes`** — the marker never swallows the failure signal (SA-0MWJ8WGQD0073MG1 AC2) |
| any | any | infrastructure failure / unparseable verdict / tainted `No` | **untouched** (producer decision Q3) |

The runner **never** writes `--needs-producer-review no` on any path: it may
preserve a stored `false`, but it never clears a review.

### Where the signal comes from

After the production predicate, `_passing_audit_producer_decision(ctx)` decides
whether a passing top-level audit still needs a producer at all
(SA-0MVZNECSD005XB42 AC2):

- new candidate-false-positive tracking chores created this run → **required**
  (the producer decides on each new candidate once);
- any `uncertain` classification or genuinely blocking finding → **required**;
- only medium/low `confident-false-positive` findings that are already tracked
  by a live chore or accepted by a waiver → **no decision required**, nothing
  is written;
- the item is itself an audit-generated tracker chore (`CFP-Chore-Key` marker
  or the candidate-false-positive annotation) → **no decision required**, nothing
  is written;
- otherwise → the content-scoped reason above applies (unreviewed or changed
  content → **required**).

This is what lets releases converge: a repository with deliberate lint patterns
no longer re-arms its release gate on every audit cycle.

### Where the signal comes from

At audit start the runner captures the item's stored audit record
(`_fetch_prior_audit` / the freshness gate's own fetch via
`_check_audit_freshness(..., audit_sink=...)`) and normalises it with
`_summarise_prior_audit` to
`{readyToClose, fingerprint, auditedAt}`. The current (pre-audit) content
fingerprint is attached with `_compute_content_fingerprint` using the
already-fetched work item.

The pure predicate `_producer_review_preserved(wi, prior_audit)` returns `True`
only when **all** of the following hold: the item is top-level, its
`needsProducerReview` is falsy, the stored audit passed, its content
fingerprint equals the current one, **and** its implementation-evidence
fingerprint equals the current one. That combination can only mean a producer
cleared the flag after a passing audit of identical content and identical
implementation work.

Because the content fingerprint hashes only the item's own `title` + `description`
+ AC rows (SA-0MVIDI8E00063OOP), it alone is **content-scoped**: comments,
lifecycle flips and unrelated commits never invalidate a review; a material
content change does (a fresh review is then required).

### Implementation-evidence freshness (SA-0MY1K57NU003F1X3)

A producer review also only covers the implementation work it reviewed. The
content fingerprint deliberately performs **zero git invocations**, so it
cannot see a remediation commit that lands while the item's title/description
stay unchanged. A separate, additive fingerprint closes that gap without
changing the content fingerprint (schema 2/3 stay byte-identical, keeping the
ContextHub parity contract intact):

- **Digest:** `Implementation evidence fingerprint (v1): <sha256>` — a sha256
  over the canonical JSON payload `{"schema": 1, "commits": [<sorted full
  commit SHAs>], "paths": [<sorted touched paths + Key Files>]}`.
- **Attributable commits (reuses existing evidence conventions):** commits
  whose message references the item id (`git log --all --fixed-strings
  --grep=<id>`, the implement-skill `<WIP-id>: <summary>` convention) plus
  commit hashes recorded in the item's comments
  (`_extract_comment_commit_hashes`, validated with `git rev-parse`). Paths are
  the changed files of those commits plus the description's Key Files section.
- **Benign updates never re-arm:** a comment without a new commit citation, a
  lifecycle flip, or an unrelated repository commit leaves the digest
  unchanged (the fingerprint only sees commits attributable to *this* item).
- **Persistence:** `_phase_report` computes the digest at persist time beside
  the content fingerprint (`ctx.evidence_fingerprint`) and embeds the versioned
  line in the report. `_summarise_prior_audit` extracts it into
  `evidence_fingerprint` / `evidence_fingerprint_schema`, and `_phase_gate`
  attaches `currentEvidenceFingerprint` for the pre-audit comparison. The
  decision reason distinguishes `implementation work changed since the last
  producer review` from a content change.
- **Fail-safe:** a missing/legacy evidence fingerprint, a git failure, or an
  unreadable work item yields `None` → ambiguous → flag (`implementation
  evidence unavailable (fail-safe)`). Ambiguity never preserves a review.
- **Ship-triggered:** the unchanged-pass carve-out requires both digests to
  match; a new implementation commit after the prior review still resolves
  `required` even on a `--ship-triggered` verification run.

### Fail-safe direction

Every ambiguous case resolves to **flag**, never to preserve: no prior audit, a
prior non-passing audit, a legacy/fingerprint-less report, a missing
implementation-evidence fingerprint, or a failed `wl audit-show`. A spurious
review request is a nuisance; a silently discarded review gate is a
release-safety defect.

### Ship-triggered runs (SA-0MW92TODX00064XQ)

A ship-triggered audit — the ship skill's Step-2 audit readiness gate, Step-6
final-validation sweep, and pre-flight `--refresh-audits`, all of which invoke
`audit_runner.py issue <id> --strict --ship-triggered` — is a release-gate
**verification re-audit**, not an independent review. Its carve-out is scoped to
the **unchanged pass** (SA-0MWJ8WGQD0073MG1 AC1/AC3):

- a top-level `Yes` of unchanged work — a prior passing audit with the same
  content **and implementation-evidence** fingerprints, or never-reviewed work
  with no review baseline — resolves `PRODUCER_REVIEW_UNTOUCHED` with the reason
  `"ship-triggered audit - flag untouched"`;
- a top-level `Yes` whose stored content fingerprint or implementation-evidence
  fingerprint differs from the current value falls through to the normal passing
  branch and resolves `required` (AC3 — the marker is consulted only after the
  change signal is evaluated);
- a top-level `No` falls through to the failing branch and resolves `required`
  (AC2 — the marker never swallows the failure signal).

The change signal is the existing preserved-review predicate
(`_producer_review_preserved`), computed once before the marker check — no new
fingerprint logic. Only the flag write is suppressed on the unchanged pass;
`Yes` still advances to `completed`/`in_review`; `No` still demotes to
`open`/`plan_complete` (subject to cascade-demotion suppression); the persisted
report still records the verdict plus a `Producer review: untouched
(ship-triggered audit - flag untouched)` metadata line (see *Recording the
decision*). Marker-free (independent) runs are unchanged: an independent
top-level `Yes` with a producer decision required still flags, and an
independent top-level `No` still flags (parent AC2).

The marker is set **only** by ship-automated invocations. Surfaced manual
remediation commands (operator-invoked) — `buildRemediationCommand()`
(`audit_runner.py issue <id> --strict`), the offline refresh hint
(`audit_runner.py batch --strict`), and `check-freshness` probes — carry **no**
`--ship-triggered`, so an operator-run audit keeps exactly the independent
flagging behaviour above. It cannot leak: the flag is accepted only by the
`issue` subcommand (never `batch` / `check-freshness`), and the runner never
writes `--needs-producer-review no`.

### Cost

No new `wl` invocation on the hot path: the non-forced path reuses the
freshness gate's `wl audit-show`. The forced path (`--force` /
`--refresh-audits` / batch drains), which bypasses that gate, adds exactly one
`wl audit-show`.

### Recording the decision (durable + auditable)

`_resolve_producer_review_decision` resolves the action **once**, before
persistence, and the terminal lifecycle (`_apply_terminal_lifecycle`) reuses
it, so the flag write and the record can never disagree. The report that is
persisted carries an explicit metadata line:

```
Producer review: preserved (content fingerprint <sha256>)
Producer review: required (<reason>; previous content fingerprint <sha256>)
Producer review: untouched (<reason>)
Producer review: untouched (ship-triggered audit - flag untouched)
```

Inspect it with `wl audit-show <id> --json` (the line is inside the stored
report), so a later run or a human can see *why* the flag was set or
preserved. A `--do-not-persist` dry run still applies the flag rules but
stores no report, so the line is not written.

### Design note: why Option B+ (not a durable marker)

Option A-lite (a `producer_reviewed_at` + fingerprint marker written on every
`true → false` transition) was rejected by the producer: it requires a
ContextHub schema + CLI migration, a cross-repo blocking dependency, and
hooks on every clear path (`wl reviewed`, `wl update --needs-producer-review
false`, the ship remediation/override paths). Option B+ satisfies the
content-scoped requirement with existing state and no cross-repo change, and
upgrades cleanly to Option A-lite later. Accepted edge: a flag cleared by an
automated override is indistinguishable from a human review — both are
intentional clears and preserving them is the correct outcome.

## Re-audit coordination check

Cross-session coordination for anyone about to launch a full audit
(SA-0MSQIA84B005NHWC): **always** run the two read-only checks before
starting (or re-starting) a full audit so a session never repeats an audit
another session already completed at the same HEAD:

```bash
wl audit-show <id> --json   # existing audit: auditedAt + rawOutput verdict
wl comment list <id> --json # recent session activity on this item
```

Decision rules:

- **Do NOT re-audit** an item that is `completed`/`in_review` **with a fresh
  audit** (content fingerprint unchanged) **unless the work actually
  changed** — an edited title or description (which contains the ACs and Key
  Files) invalidates the fingerprint and makes the stored audit stale.
  Unrelated repo commits, working-tree changes, edits to files the item
  touched, and new comments no longer do (SA-0MVIDI8E00063OOP).
- When the stored audit is fresh with `Ready to close: Yes` at the current
  HEAD, the item is already audited: launch nothing, treat the verdict as
  authoritative.
- `--force` is the only way to bypass the freshness gate and must be
  justified (stale fingerprint / changed work / explicit operator request).

This is the agent-facing brief; the agent-facing summary lives in
[`skill/audit/SKILL.md`](../../skill/audit/SKILL.md).

## Parent-persisted child audits are lifecycle-neutral (SA-0MVI35BIU002MTZQ)

A child audit persisted by a **parent** run is a read-only side effect of the
parent's assessment: it must never change the child's lifecycle. This is a
recurrence of the demotion class fixed by SA-0MUJAPC680078396 and
SA-0MSGMR7CX00588TZ — both of which only guarded the item *under audit*, not
the separate `audit-set` write path used for children.

**Mechanism.** `_persist_child_audit` → `persist_audit.py` → `wl audit-set
--ready-to-close no` calls `db.revertToPlanComplete`, which unconditionally
rewrites `completed`/`in_review` → `open`/`plan_complete`. That primitive has
no notion of child exemptions, cascade suppression, or fallback provenance,
and its reversion cascades `blocked` through the worklog dependency engine.

**Contract.**

- **The demotion no longer happens at all (SA-0MX613YUO004C5ZL,
  WL-0MX58L8GA003HXM6).** `_persist_child_audit` persists with
  `persist_audit(..., preserve_lifecycle=True)`, which forwards
  `--preserve-lifecycle` to both `wl audit-set` and `wl update --audit-text`.
  The verdict is stored and the child's lifecycle is never touched, so there
  is no demotion window to race and no restore to lose. A `wl` build that
  predates the flag is detected (unknown option) and the write is retried
  without it, which is exactly when the restore safety net below applies.
- `_persist_child_audit` captures the child's pre-audit `(status, stage)` and,
  when the readback shows the lifecycle moved anyway (legacy `wl`), calls
  `_restore_child_pre_audit_lifecycle`.
  The restore is readback-verified and only issues `wl update` when the live
  state actually diverged (which can only be the reversion), so a passing
  `Yes` persist stays byte-identically untouched.
- After the child phases finish, `_restore_children_lifecycle_snapshot(ctx)`
  walks the **whole** child set against the pre-audit snapshot in
  `ctx.children` and restores any child that diverged. This cleans up the
  transient cascade (dependents blocked between the revert and the restore)
  and guarantees the full child set is byte-identical after a parent run.
- Both paths are best-effort and never fatal: the audit report is
  authoritative even if a restore could not be confirmed. A failure — readback
  unavailable, `wl update` error, or an unconfirmed readback — is **persisted
  as a comment on the child** naming the prior lifecycle and the recovery
  command (`wl update <child> --status <status> --stage <stage>`), not just
  printed to stderr, so a delivered child can never be silently parked out of
  `in_review` (WL-0MX58L8GA003HXM6 AC1). The context/cross-repo contract is
  documented in ContextHub `docs/dev/audit-child-lifecycle.md`.
- **Tainted verdicts take the same restore path.** An infra-fallback `No`
  (parse failure, timeout, provider error, concurrency limit) is not an
  explicit model assessment and must never demote a child — the same rule
  SA-0MSGMR7CX00588TZ applies to the audited item.
- **Child AC verdicts honour the exemption (F3a, corrected RCA §5).**
  `all_ac_acceptable` folds child AC verdicts into the parent's closure, so
  the aggregation itself must exclude *assessed exempt* children
  (in_review/done/deleted or snapshot-exempt **and** carrying a stored
  verdict). A child with no stored verdict (e.g. an unserviced in-main-slot
  screen) is not assessed and still counts, so it can never report the parent
  ready. Without this filter the exemption-aware `all_children_reviewed` and
  `any_child_audit_not_ready` checks are defeated by the aggregation that
  precedes them.
- **The report names the real blocker (F3b).** When the parent's own ACs are
  acceptable and closure is blocked by child AC aggregation, the report says
  so explicitly — the child ids plus the count of infra-fallback-tainted ACs
  — instead of blaming the children's *stages*. `not_reviewed` only ever
  appears inside the `Ready to close: No` branch, so it cannot drive the
  verdict (the earlier "text contradicts the verdict" claim was disproven).

## Batch drain (SA-0MTG5TP5Z008QBL5)

The runner can process MULTIPLE queued work items per dispatch window
instead of one item at a time, resolving the livelock/starvation pattern
when concurrent multi-agent dispatch lets each window audit only a single
item while the backlog grows.

### Activation trigger

Batch mode activates when the `audit-batch` priority queue holds at least
2 pending work items (`AUDIT_BATCH_MIN_QUEUE_DEPTH`); below that it is a
no-op. The **`batch` subcommand** is the explicit cross-project drain entry
point. `issue <id>` is **single-item by default**: it audits only `<id>`
(and, unchanged, its children) and never drains the shared queue.

The post-audit drain from `issue` is an **explicit opt-in** (`--batch-drain`)
and is project-scoped (see *Drain loop*); drained items always run with
`batch_drain=False` so the drain cannot recurse.

**Behaviour change (SA-0MWWE4OI1006OC42).** A plain `issue` run no longer
drains the host-wide queue after the primary audit. Operators who relied on
the implicit drain must run `audit_runner.py batch` to drain across
projects. `AUDIT_BATCH_DRAIN=0` is a **hard disable** of an explicitly
requested drain: it has no "auto-on" meaning and the environment variable
never triggers a drain by itself.

### Queueing model

- The **batch queue** (`audit-batch`) holds WORK-ITEM ids (e.g.
  `SA-XXX`) with their priorities — never `audit:` admission tickets. It
  is separate from the per-launch admission queue (`audit`), so draining
  never steals a live launch's admission ticket and never perturbs queue
  positions of contending audits (SA-0MTG5RYH8005RQNM).
- **Cross-project entries** (LP-0MW96A9GW009KVF7, parent
  LP-0MW0KZUJP0019SLS AC2): every entry carries an owning **project root**
  (the checkout root whose `.worklog` holds the item). The queue is
  physically host-wide, so a repo-A `batch` drain can dequeue an item enqueued
  by repo B; the per-entry root makes that safe — each item drains against its
  own worklog. Legacy entries (written before the field, or by a producer
  that cannot resolve ownership) carry no root and keep today's single-root
  routing (AC5). A **`batch`** run is unscoped and may take any entry
  (cross-project window). An **`issue --batch-drain`** run is scoped to the
  audited item's owning root: foreign-rooted entries and rootless legacy
  entries are left queued untouched (never dropped) and counted as
  `skipped_foreign` / `skipped_unattributed`, so a single-item remediation
  cannot be hijacked by another project's backlog (SA-0MWWE4OI1006OC42).
- A producer (operator/herdr dispatch) enqueues items, or the `batch`
  subcommand **primes** the queue from `wl list --stage in_review --json`
  when it is below the depth threshold: candidates are ordered by queue
  priority (critical > high > medium > low) then by `createdAt`
  (oldest first = FIFO within tier), capped at N. Re-priming is
  idempotent (duplicate ids are not re-written). Priming selects only
  items that need an audit — see *Backlog larger than queue capacity and
  pending-only priming* below.

### Backlog larger than queue capacity and pending-only priming (SA-0MY1K59PU0041Y9U)

Two failures in the 2026-12-22 release session drove this gate: priming a
51-item backlog crashed the drain (`in_review` > queue capacity) and a
re-launched `batch` kept re-enqueueing the oldest 26 items that already had
a fresh passing audit, so the 26 actually missing an audit were never
reached.

- **Backlog-sized capacity (AC1).** The shared `PriorityQueue` default
  capacity (50) is a dispatch cap, not an audit-backlog cap. Priming now
  opens the queue with capacity `max(AUDIT_BATCH_QUEUE_MAX_DEPTH (default
  500), already-queued + about-to-be-enqueued)` via `_open_batch_queue`, and
  enqueues fail-fast (`timeout=0`) with a warning naming any entry left
  unqueued. A backlog of any size therefore primes instead of blocking for
  the whole drain budget and raising `TimeoutError`. Priming also reports
  its progress on stderr (`Audit batch prime: candidates=… scanned=…
  selected=… enqueued=… not_enqueued=… queue_depth=… queue_capacity=…
  scan_limited=… missing=… stale=… transient=… failing=… fresh=…`).
- **Pending-only selection (AC2).** Each candidate is classified with the
  runner's OWN freshness contract — `_check_audit_freshness`, passed the
  `wl list` row as `work_item` so no extra `wl show` is issued — never a
  second freshness implementation. `fresh` (fresh AND `Ready to close:
  yes`) is the only classification excluded from priming; `missing` (no
  usable stored audit), `stale` (stored audit the gate rejects) and
  `transient` (the gate itself failed — fail open) are selected first,
  and `failing` (fresh but non-passing: the work needs attention, not a
  re-audit) is selected last so it can never crowd out real pending work.
  `--force` disables the freshness filter (`pending_only=False`), because a
  forced drain asks for re-audits regardless. The missing-vs-stale label is
  a reporting/ordering hint read from the `wl list` row's own
  `auditedAt`/`auditResult`; it never decides selection. Candidates are
  re-sorted into need order and then priority + oldest-first, so selection
  and drain order agree (AC2).
- **Bounded scan.** The freshness scan stops after
  `AUDIT_BATCH_PRIME_SCAN_LIMIT` (default 250) candidates and reports
  `scan_limited=true`, so priming a very large backlog stays bounded in
  wall-clock time.
- **Continuing drain (`--drain-all`, `AUDIT_BATCH_DRAIN_ALL`).** Off by
  default (one window per `batch` run, unchanged). With the flag the
  subcommand repeats windows, re-priming between them and excluding ids
  already drained in this run, until the queue falls below the drain
  threshold, a window processes nothing new (a failed audit is never
  re-enqueued forever), or the total `AUDIT_BATCH_TIMEOUT` budget elapses —
  one background run drains a large backlog. The JSON summary then carries
  `windows`, `total_items_processed`, `all_items_included`,
  `window_metrics` and the priming summary.
- **Consistency and resumability (AC3).** Queue writes stay the shared
  queue's atomic file operations. A `KeyboardInterrupt` mid-drain exits
  130 after reporting how many entries are still queued; the not-yet-drained
  entries stay queued, and an item dequeued but not completed is put back
  on the queue at the point of interruption, so the next run resumes with
  it.

### Drain loop

`_batch_drain_cycle` dequeues in strict priority + FIFO order and per
item: skips `audit:` tickets, the caller's own primary item, and
duplicates; audits via the FULL single-item pipeline (`cmd_issue`:
claim, freshness gate, phase gates, persist, verified lifecycle); every
item's pi calls acquire/release host-wide slots, so the **concurrency
slot is released between items** — another process can use the slot
before the next item is dequeued. **Cross-project routing** (AC3): the
item's stored project root is passed through to the audit, so each item
is audited against ITS OWN `.worklog` (`<root>/.worklog`) rather than the
drainer's default; a `None` root (legacy entry / undeterminable
ownership) falls back to the drainer's own worklog dir — the documented
fail-open, preserving single-host behaviour (AC5). The loop stops when
the queue is empty, `--max-items N` is reached, or the wall-clock budget
elapses — whichever comes first; remaining items stay queued for the next
window. A single item's audit failure is logged and does not abort the
window.

**Project scoping for `issue --batch-drain` (SA-0MWY4MDMY004DPMT).** A drain
requested from an `issue` run is scoped with
`PriorityQueue.dequeue_matching`: only entries whose stamped owning root
matches the audited item's owning root are dequeued, and only the matching
entry file is unlinked. Foreign and rootless legacy entries are never
rewritten or dropped (repeated runs leave the queue byte-for-byte
equivalent) and remain available to their own project's drain or to the
unscoped `batch` window. When the audited item's owning root cannot be
determined, the scoped drain audits nothing and reports every entry as a
skip. The unscoped `batch` drain is unchanged.

### Configuration

| Setting | Env var | Default |
|---|---|---|
| Items per window | `AUDIT_BATCH_MAX_ITEMS` | 5 |
| Wall-clock budget | `AUDIT_BATCH_TIMEOUT` (seconds) | 1800 (30 min) |
| Activation depth | `AUDIT_BATCH_MIN_QUEUE_DEPTH` | 2 |
| Explicit-drain hard disable | `AUDIT_BATCH_DRAIN=0` | enabled (never auto-on) |
| Batch-queue capacity floor | `AUDIT_BATCH_QUEUE_MAX_DEPTH` | 500 |
| Candidates inspected per priming scan | `AUDIT_BATCH_PRIME_SCAN_LIMIT` | 250 |
| Continuous draining | `AUDIT_BATCH_DRAIN_ALL` | off |

CLI: `audit_runner.py batch [--max-items N] [--timeout S] [--drain-all]`
(standalone cross-project window; `--json` emits a machine-readable
summary), and
`audit_runner.py issue <id> [--batch-drain | --no-batch-drain]`
(`issue` is single-item by default; `--batch-drain` opts in for that run and
is scoped to the audited item's owning project).

### Observability (AC5)

Every window emits exactly one stderr line with
`batch_start`, `batch_end`, `items_processed`, `queue_remaining`,
`items_included` (ISO timestamps; including zero-item windows). For
cross-project windows the additive per-project map
`projects_included={project_root: [item_ids...]}` is appended, so the
report shows which repositories contributed to the window (AC4); a
single-project window emits an empty map (backward compatible). A **scoped**
`issue --batch-drain` window also appends `skipped_foreign` (entries left
queued because they belong to another project) and `skipped_unattributed`
(legacy entries with no stamped owning root), both `0` for an unscoped
`batch` window (SA-0MWY4MDMY004DPMT AC3).

## Cross-host audit lease (LP-0MW96A9GW009KVF7)

The audit skill holds a **cross-host audit-tier lease** on the proxy for
the lifetime of each run (parent epic LP-0MW0KZUJP0019SLS AC1): at most
`audit_admission.max_audits` (default 1) audits hold a lease across ALL
client hosts, so a second host's audit WAITS instead of competing for the
one local `llama-server` GPU. The proxy owns the cap and the lease
registry (`llm` repo, LP-0MW95FYMH006XYNK); this repo ships the client:

- **Acquire** at run start (`audit_lease_begin`): `POST
  /llama/local/audit/lease {session_id}` where the session id is
  `audit-<issue>-lease-<uuid8>` (the proxy identifies audit-tier sessions
  by the `audit-` prefix).
- **Renew** between phases and **release** in the finally block, so every
  exit path (success, scope error, abort, crash) frees the slot; a
  crashed holder's lease expires via the proxy's TTL backstop regardless.
- **Nested runs reuse** the outer lease (children, batch drains) — one
  identity per process, never a double acquire.
- **Fail-safe by construction**: a proxy error, timeout or a saturated
  `audit-budget-saturated` refusal after bounded retries
  (`AUDIT_LEASE_ACQUIRE_RETRIES`, default 3, honouring the hinted
  `retry_after_s`) proceeds WITHOUT a lease under the legacy per-host
  guards — a second audit never hangs indefinitely behind the running
  holder (documented fallback).

### Lease configuration

| Setting | Env var | Default |
|---|---|---|
| Enable lease client | `AUDIT_LEASE_ENABLED=0` disables | enabled |
| Per-request HTTP timeout | `AUDIT_LEASE_TIMEOUT` (seconds) | 5 |
| Saturation retries | `AUDIT_LEASE_ACQUIRE_RETRIES` | 3 |

## Descendant cascade on a passing parent audit (SA-0MUR7Y3BJ004FGPP)

When a parent's audit verdict is `Ready to close: Yes` and the terminal
transition has been **verified** (`wl show` readback, WL-0MSVVFBJ2003RRYK),
`_apply_terminal_lifecycle` invokes `_cascade_descendants_terminal`:

- **Helper:** `_cascade_descendants_terminal(parent_id, audit_timestamp, runner, worklog_dir, persist)` walks the full recursive subtree via `_iter_descendants_with_state` (`wl show <id> --children --json`). For each descendant that is not already terminal (`stage: done`) and not `deleted` it issues `wl update <id> --status completed --stage done --json`, then `wl comment add <id>` naming the authorising parent and the audit timestamp.
- **Invocation point:** only the verified `ctx.audit_verdict == "yes"` advance branch (`cascade_authorised`), after the parent's own transition succeeds; never on the `No`, restore, fallback-tainted, or partially-applied branches.
- **Authorisation:** a passing audit verdict is the sole authorisation — `status`/`stage` alone never triggers a cascade. A non-passing parent therefore still refuses to close over non-terminal descendants (SA-0MU2OY1N9000XL2H unchanged).
- **Idempotence / `deleted`-safety:** already-terminal and `deleted` descendants are skipped before any update or comment, so re-auditing a passing parent produces no further mutations and no duplicate comments; nothing is ever re-opened or resurrected.
- **Dry-run:** `--do-not-persist` suppresses the cascade entirely (the call site guards on `ctx.persist`, and the helper also early-returns).
- **Non-fatal:** a per-child `wl` failure is caught, logged to stderr, and does not abort the audit; the next passing audit completes the remaining cascade.
- **Worklog routing:** the helper reuses `_run_wl`, so `--worklog-dir` is resolved through the shared helpers and the cascade targets the item's own store regardless of cwd.

> **Audits recorded outside the runner.** The audit-side cascade above fires
> only on the runner's verified `Ready to close: Yes` path. An audit recorded
> manually / via `wl audit-set` (in the worklog CLI, outside this repository)
> bypasses it, so an audit-ready parent can reach the ship close step with a
> non-terminal subtree. The ship close step's **fallback cascade**
> (SA-0MUR7Y3BJ004FGPP recurrence) covers that gap: it cascades a passing
> parent's non-terminal descendants to `completed`/`done` before closing the
> parent. See
> [release-process.md](release-process.md#3-work-items-are-automatically-closed)
> and the ship-side section below.

### Ship-side terminal-descendant exclusion and producer-review reporting (AC2/AC4)

`closeWorkItemsAfterRelease` computes `collateral` as descendants that are
neither release candidates nor terminal (`stage: done` / `status: deleted`,
resolved via the injected `getItemLifecycleFn`, default `getItemLifecycle`).
A descendant whose lifecycle cannot be resolved is treated as non-terminal
(fail-safe), preserving the SA-0MU2OY1N9000XL2H scope guard. This is
defence-in-depth for the audit-side cascade above (SA-0MUR7Y3BJ004FGPP AC4,
overlapping SA-0MUJKPDAA002VVDP).

When a refused parent's collateral includes a descendant held back solely
because `needsProducerReview === true` (a candidate skipped with the flag still
set), that descendant is classified separately and the refusal reason names the
producer-review cause — `Refused: descendant(s) need producer review: …`, or
appended to the generic out-of-scope message for a mixed subtree — rather than
being lumped under the generic collateral list. The classification is exposed
as `refusedItems[].needsProducerReview`; the parent is still refused, so the
scope guard is not weakened (SA-0MUJKPDAA002VVDP AC2).

### Ship-side fallback cascade for an audit-ready parent (recurrence)

When a candidate has non-terminal collateral descendants but its own audit is
passing (`getParentAuditFn` → `readyToClose === true`, default
`getParentAudit` = `wl audit-show <id> --json`), `closeWorkItemsAfterRelease`
cascades each non-terminal descendant to `status: completed, stage: done` via
the injected `runCascadeCommand` (default `wl update` + `wl comment add` naming
the parent and audit timestamp), then closes the parent. The cascade is
**authorised by the passing audit verdict only** — a missing/non-passing audit
leaves the descendant in the collateral set, so the parent is still refused and
the scope guard is preserved. A per-child cascade failure is caught, logged,
and that child stays collateral (a partially-cascaded subtree is refused, never
force-closed). Under `--dry-run` the planned cascade is reported and
`cascadedItems` is populated, but no `wl` mutation is performed. The cascade is
idempotent for terminal (`stage: done`) / `deleted` descendants, which are
already excluded from the collateral set before the cascade.

This closes the gap left by audits recorded **outside** the audit runner
(`wl audit-set` / manual approval), which bypass the audit-side cascade above.
Result/return fields: `cascadedCount` and `cascadedItems`
(`{id, ancestorId, auditTimestamp}`).

### Ship-side close verification (SA-0MUXA5ZNZ0019QY5)

The close step does not trust the `wl close` exit code. After each attempted
close it re-reads the item's persisted lifecycle through the injectable
`getCloseStateFn` boundary (default `getItemLifecycle`, a live `wl show`) and
counts the item as closed only when `status === "completed"` **and**
`stage === "done"`. A close that exits 0 but does not persist — the
concurrent-`wl sync` lost-update race (WL-0MUXA5RI2009EUTJ) — is retried
exactly once and re-verified; if it is still not terminal (or the state read
throws/returns `null` — fail-safe) the item is reported in `unclosedCount` /
`unclosedItems` (`{id, title, reason}`) by id and `success` is `false`, so the
release summary never claims blanket success. The step remains non-blocking.

## Scripts

- **Runner:** `./scripts/audit_runner.py` — `python3 ./scripts/audit_runner.py issue|project <id> [--do-not-persist] [--timeout SECONDS] [--parent-timeout SECONDS] [--batch-phase2] [--child-in-main-slot] [--no-child-in-main-slot] [--max-concurrency N] [--green-run SHA|HEAD] [--run-tests] [--audit-children] [--max-child-audits N] [--ship-triggered] [--pi-bin] [--model-source] [--debug-log] [--json] [--force] [--worklog-dir DIR] [--code-root DIR] [--checkpoint-dir DIR] [--no-checkpoint]` — `--code-root` (env `AUDIT_CODE_ROOT`) supplies an explicit code-repository root for the git-derived evidence, independent of the worklog (LP-0MVZ6R5H8007NYLR; see *Explicit code-repository root for cross-repo items*)
- **Persister:** `./scripts/persist_audit.py` — persist from stdin, file, or CLI string

**Cwd-independence (`--worklog-dir`):** every `wl` invocation made by the runner
(including the status lifecycle) **and by `persist_audit`** targets the correct
worklog store regardless of the caller's working directory — including the
standalone `persist_audit.py` CLI, which resolves the store itself when no
`--worklog-dir` is passed (SA-0MSKQERKH002IBLG). Resolution order for each
`wl` command:

1. Explicit `--worklog-dir DIR` (highest precedence — overrides everything).
2. Prefix-to-project sibling scan: the work-item id prefix (e.g. `OSL-…`)
   is matched against sibling projects' `.worklog/config.yaml`
   (relative to the framework repo root's parent — the scan base is derived
   from this module's own location, never from the caller's cwd, so it works
   from the skill install directory or any other non-project cwd).
3. Cwd-chain fallback: detect the worklog root from the current directory,
   git root, or nearest ancestor.
4. No flag — `wl` resolves from cwd.

**Launch context and per-audit scope (LP-0MSQ32HNR007AI6B, revised by
SA-0MSRLECW2001AA15):** the *project scope* is resolved from the
worklog-derived owner into a **per-audit target root** used by every
scope-sensitive consumer. The runner's git-derived content follows the
worklog (SA-0MSLLGDW00098UCC) and — since SA-0MSRLECW2001AA15 — so do the
former launch-cwd-bound consumers. Before any phase runs (and before any
pi/model call) the runner verifies:

1. **Owning project** — the item's id prefix resolves to its owning project
   via the prefix-to-sibling scan (explicit ``--worklog-dir`` takes
   precedence: its parent is the expected project). A launch from a
   **determinable** non-owning cwd is no longer fatal: the run proceeds
   against the owning project and emits a one-line **stderr** warning naming
   the launch and owning roots (never in the report or ``--json`` output).
   A worktree of the owning project counts as owning (same git repository).
   When the owning project root cannot be determined (no ``--worklog-dir``,
   unknown item prefix, no sibling match), the run aborts with `Error:
   Undeterminable project scope: ...` before any phase runs — never a silent
   fallback to the launch cwd's repository for git-derived content.
2. **Git scope and per-audit consumers** — every git command issued by the
   runner targets the worklog-derived owning root (`git -C <owning_root>`
   when it differs from the launch root), so launching from any cwd audits
   the owning project's repository. A launch from the owning project — or a
   worktree of it (same git repository) — keeps git resolving to that
   checkout (byte-identical commands), so worktree-only changes and the
   worktree branch HEAD stay correct. The residual ``TARGET_PROJECT_ROOT``
   consumers — code-quality scan, remediation loop, ``_repo_index``
   fallback, debug-log directory, and the F3 suite-execution cwd — now read
   the **per-audit target root** (stored on ``_AuditContext`` and published
   for deep helpers), so a foreign-cwd launch never scopes them to the
   launch directory. ``TARGET_PROJECT_ROOT`` itself is retained only as the
   cwd-derived fallback for direct/unit callers.
3. **FILE SCOPE manifest** — before Phase 1 and again before Phase 2, the
   manifest must reference the item repository's files; a manifest built
   from the audit skill's own tree (or lacking the item repo) aborts with
   `Error: Audit scope error:` and a non-zero exit instead of emitting
   misleading "unmet" verdicts. The manifest is validated against the root
   it was **built** from — the per-audit target root, i.e. the code root
   when `--code-root` is set — never the worklog owner
   (`_scope_validation_root`, SA-0MWO59IMN000RUHM). The Phase 1 scope error
   is **fatal**: `_phase1_parent_screening` raises `AuditScopeError`, so the
   run exits non-zero, persists **no** report, and restores the pre-audit
   status/stage. Before this, Phase 1 printed the error and continued,
   persisting a `Ready to close: No` report whose acceptance-criteria table
   was empty.
4. **Child persistence** — a child audit that cannot be persisted
   (`wl audit-set` rc!=0, e.g. "Work item not found") aborts the run with a
   non-zero exit; `PERSIST_CONTENT_INVALID` (fallback notice persisted)
   remains a warning (the child audit is usable).

### Explicit code-repository root for cross-repo items (LP-0MVZ6R5H8007NYLR)

The rules above scope the audit to the **worklog-owning** project. A
**cross-repo** item breaks that assumption: it is tracked in one project's
worklog while its delivered code lands in another project's repository
(recorded precedent: `LP-0MVVYQ1U3006GDWT`, `LP-0MVSB0E7W003IMH4` — item in
the `llm-manager`/`LP` worklog, code in `~/projects/SorraAgents`). Auditing
such an item against the worklog owner looks for its commits in the wrong
repository (the merge gate fail-opens), resolves an empty/wrong code-quality
file set, and builds a Phase 2 FILE SCOPE manifest from Key Files that do
not exist in the target repo — a correct model judgement would then mark
every AC `unmet`/`partial`.

**`--code-root DIR`** (env **`AUDIT_CODE_ROOT`**) decouples the git-derived
content from the worklog by supplying an explicit **code-repository root**:

- **Scoped by the option** — the Phase 1 merge gate, the file-scope manifest
  (changed files + repo index) **and its validation root**, the audited HEAD
  attestation, `--green-run` evidence, the code-quality scan, the **Phase 1/2
  model-session cwd** and the **cross-repo pre-flight** all resolve against
  `DIR`. Internally the value becomes `per_audit_root` (`git_root`), is
  wrapped into the runner via `git -C <DIR>`, and is published as
  `_AuditContext.per_audit_project_root` (and `_AuditContext.code_root`) so
  every residual consumer follows it.
- **Model-session cwd (SA-0MWVZYS4S0006OCN Defect 1).** Every Phase 1/Phase 2
  `pi` model session is spawned with its `cwd` pinned to the per-audit root
  (`_ACTIVE_AUDIT_ROOT`, which is `DIR` when `--code-root` is supplied) rather
  than the runner's launch directory. Relative Key File / touched-file / FILE
  SCOPE manifest paths in the prompt, and the session's own `read`/`ls` tool
  calls, therefore resolve in the **code repository** even when the runner is
  launched from the worklog owner. Outside a run `_ACTIVE_AUDIT_ROOT` is
  `None` and the spawn inherits the launch cwd (the historic behaviour for
  direct/unit callers).
- **Launching from the worklog owner is supported.** Because the model-session
  cwd and the cross-repo pre-flight both honour `DIR`, a cross-repo audit no
  longer has to be launched from the code repository: launching from the
  worklog owner's checkout with `--code-root <sibling>` yields the same
  evidence as launching from the sibling itself.
- **Default — owning project.** With neither the flag nor the env var the
  behaviour is today's: the worklog-derived owning root (or a worktree of
  it). Precedence is `--code-root` flag > `AUDIT_CODE_ROOT` env > owning
  project.
- **`wl` routing is untouched.** `--code-root` never leaks into
  `_run_wl`/`resolve_worklog_flags`; `--worklog-dir` (and the
  prefix-to-sibling scan) keeps governing every worklog read/write, so the
  two axes — code root and worklog — are independent. The option never
  changes `_verify_launch_context`'s ownership verdict.
- **Fail closed on a bad value.** A non-existent directory or a non-git
  directory is a hard `Error: Audit scope error: ...` with a non-zero exit
  and **zero** `pi` calls, matching the other scope errors.
- **Cross-repo pre-flight is skipped when a code root is supplied
  (SA-0MWVZYS4S0006OCN Defect 2).** The cross-repo detection below is only
  correct for the *no-explicit-code-root* case, so it is skipped entirely
  when `--code-root` / `AUDIT_CODE_ROOT` is present — the operator has
  already scoped the audit to the correct repository. This lets a
  cross-repo **child** item (whose Key Files are all code-root-relative)
  proceed instead of aborting with `… No explicit code root was given`
  despite `--code-root` being passed.
- **Fail closed without the option (cross-repo detection).** When no code
  root is supplied and the item's resolved touched-file set is **entirely
  absent** from the owning repo while present in a sibling project, the run
  aborts with an `Audit scope error` naming the sibling repository, before
  any Phase 1 model call. When the touched set is empty/undeterminable the
  check is skipped (fail open) and the FILE SCOPE manifest coverage check
  remains the backstop.
- **Scope-evidence abort guard (WL-0MXMR5E3Q002UXD0) — additive.** The
  pre-flight above answers "is the item's touched set entirely absent from the
  owning repo?"; `_detect_scope_evidence_error()` answers a different question
  and leaves `_detect_cross_repo_scope_error()`'s absent-file contract
  unchanged. It runs immediately after the merge gate, when the gate resolved
  **no** commits *and* no branch for the item — signalled by the structured
  `_AuditContext.merge_gate_no_evidence` flag, never by matching the
  human-readable "no commits/branch resolved" evidence string, so a wording
  change cannot silently disable the guard — **and** the item's touched-file
  set carries **positive evidence** that the audited root does not hold the
  work:
  - a touched path resolving outside the audited root
    (`_path_is_outside_root` — symlink-resolving, same-repository worktrees
    inside),
  - a touched path held by a sibling project root (`_sibling_project_roots`
    / `_sibling_repo_holds_path`) **and absent from the audited root** —
    repo-local paths shared with sibling checkouts (every checkout carries
    `.worklog/config.yaml`; SA-0MY136N8A008ZRZJ) are evidence *for* the
    audited root, never against it, or
  - a commit sha named by the item that the audited repository cannot resolve
    to a commit object (`_AuditContext.integration_absent_shas`, retained by
    `_resolve_item_integration_evidence` instead of being dropped). Only
    tokens `_is_commit_sha_reference` accepts as plausible commit citations
    count: decimal runs, `label:`/`label=` glued marker values and run-ID
    tokens introduced by a `run id(s)` label or `run_id=` marker (quoted
    `AUDIT_RELIABILITY_SUMMARY` run IDs) are never commit references
    (SA-0MXYX5J1B000YE9E, SA-0MY136N8A008ZRZJ).

  It **fails closed only on positive evidence**: a path that is merely missing
  or unresolvable is *no* evidence and keeps today's fail-open, so a same-repo
  docs/admin item that legitimately carries no merge-gate evidence audits
  exactly as before. The guard evaluates against the **effective audited root**
  (`--code-root` when supplied, else the worklog owning root), so a correct
  explicit code root **suppresses** it and the WL-0MWZI6QJ1004FKHI
  no-abort-with-code-root contract is preserved; a code root that does not hold
  the item's files still aborts (operator error worth surfacing). The abort
  raises `AuditScopeError`, reusing the existing handler: non-zero exit,
  **zero** `pi` calls, no persisted report, pre-audit lifecycle restored and
  `needsProducerReview` untouched (a scope error is a launch error, not a
  producer decision). Its message names the touched paths, the audited root,
  the likely owning repository(ies) and — only when no `--code-root` was
  supplied — the suggested `--code-root <repo>` re-run; when an explicit code
  root was already given it instead directs the operator to verify that
  repository holds the item's files and that the commit reference(s) are
  correct (SA-0MY136N8A008ZRZJ). When the guard lets a run proceed but the
  scope stayed unresolved,
  the report still records it — see the *unresolved-scope statement* under
  *Audit Scope in the report* below.

**Symlinked `skill/**` makes the default scope silently wrong
(WL-0MXMR5XSF002KKJF).** The failure mode above is the loud one — the item's
files are simply absent. The quiet variant is a path that escapes the
repository *through a symlink*. The recorded case is ContextHub's
`skill/shared -> ~/.pi/agent/skills/shared` → the SorraAgents checkout, so the
Key File `skill/shared/tree_coverage.py` **exists** in the worklog owner's root
while its content, its git history and its tests live in SorraAgents. Read the
shape generically: any symlinked `skill/**`, `packages/**` or vendored
directory that leaves the owning repository — any path escaping the repository
through a symlink — makes the default worklog-owner scope silently wrong,
because:

- **Existence is not evidence.** A touched path existing in the owning root
  does not prove the scope is correct: `_detect_cross_repo_scope_error()`
  skips as soon as *any* touched path exists there, and a symlink satisfies
  that probe. Classify with `_path_is_outside_root()` (which resolves
  symlinks) instead of an existence check.
- **No git-derived evidence contradicts it.** The path is *untracked* in the
  owning repository (`git ls-files -- <path>` returns nothing), so the file
  scope manifest, the HEAD attestation and the merge gate all resolve to "no
  evidence" rather than to a contradiction — the merge gate records "no
  commits/branch resolved for the item" and, before WL-0MXMR5E3Q002UXD0,
  fail-opens.
- **The verdict reads as a real rejection.** The audit publishes a specific,
  plausible, fully-cited `Ready to close: No` about a tree the item never
  touched. Recorded incident (WL-0MXMGGFT900783BE): an item delivered in
  SorraAgents was demoted `completed`/`in_review` → `open`/`plan_complete`
  with `needsProducerReview` because a documentation Key File was "absent from
  this checkout" — true of ContextHub, false of the repository holding the
  work.

**Detection signal — read the three together, never individually:**

1. a Key File that exists in the audited root but resolves through a symlink
   out of it (`readlink -f <path>`, or `_path_is_outside_root()` reporting it
   *outside*);
2. the same path untracked in the owning repository (`git ls-files`);
3. a merge gate that resolved no commits/branch for the item — historically an
   unevidenced "Merge gate: no commits/branch resolved" line only, and from
   WL-0MXMR5V4C005IIDD an explicit
   `Scope verification: could not be verified — …` line in the persisted
   report's `## Audit Scope` section.

**Remedy.** Re-run with `--code-root <repo>` naming the repository that holds
the item's files — for the recorded case
`--code-root /home/rgardler/projects/SorraAgents`. Since WL-0MXMR5E3Q002UXD0
the same mis-scoped launch fails loudly instead of returning a plausible `No`:
`Audit scope error: …` naming the touched paths, the audited root, the likely
owning repository and the suggested re-run, with **zero** `pi` calls.
- **Read-only.** The option only *selects* a scope for read-only git queries
  and test-cache reads; the runner never fetches, checks out or mutates the
  code repository. The read-only audit mandate is preserved.
- **Same-repo no-op.** For an item whose code lives in the owning repo,
  passing `--code-root <owning-root>` (or the worktree checkout) is a strict
  no-op: identical manifest, HEAD attestation and verdict — the git command
  stream is byte-identical.
- **Code-quality scan is cwd-independent (SA-0MWQZGQVH003JWG1).** With
  `--code-root DIR` the code-quality file scope is resolved against `DIR`
  (never the launch checkout), and the linter subprocess runs with its cwd
  pinned to `DIR` (`_invoke_pinned`), so relative path arguments and ruff
  config discovery both resolve under the code root. Launching from a
  checkout other than `DIR` therefore no longer fabricates `E902 No such
  file or directory` findings for files that exist under `DIR`
  (WL-0MWTZEDWG008YMGQ). A path that does not exist under the code root is
  dropped from the scope before linting; when the whole scope is filtered
  out the scan is skipped with the documented empty-scope reason rather than
  widening to a whole-repository lint. Launching from the code root remains
  the safest option — it keeps `wl` resolution and the launch context
  aligned — but it is no longer *required* for a correct linter result.

Cross-repo invocation:

```bash
python3 <framework>/skill/audit/scripts/audit_runner.py issue LP-XXXX \
    --worklog-dir /path/to/worklog-owner/.worklog \
    --code-root /path/to/code-repo
```

Every persisted report states the resolved scope in a **`## Audit Scope`**
section (code root + worklog root) — see *Audit Scope in the report* below —
so a reader can tell which repository the evidence came from without
remembering which flags were passed.

To audit an item, cd into its owning project root and launch from there:

```bash
cd /path/to/owning-project
python3 <framework>/skill/audit/scripts/audit_runner.py issue OSL-0MSABC7SB001NVUN --do-not-persist
```

The runner is cwd-independent for both `wl` resolution and git-derived
content: launching from any directory (e.g. the skill install dir) with
`--worklog-dir` pointing at the audited project audits that project's
repository, and every per-audit consumer (code-quality scan, debug-log path,
repo-index fallback, F3 suite-execution cwd) now targets the owning project
too. If auto-resolution cannot determine the target store while launching
from the owning project root, pass an explicit dir:

```bash
python3 <framework>/skill/audit/scripts/audit_runner.py issue OSL-0MSABC7SB001NVUN \
    --worklog-dir /path/to/owning-project/.worklog
```

Failure diagnostics surface the real `wl` error (stdout JSON error field first,
then stdout text, then stderr) instead of empty stderr.

**Test-suite sibling-scan isolation (SA-0MUIMLPLH006TKY1):** the audit flow
tests audit synthetic ids (e.g. `TEST-1`) whose prefix can collide with a stale
worklog left on the host. The shared autouse fixture
`_default_resolvable_ownership` (`skill/audit/tests/conftest.py` and
`tests/conftest.py`) therefore redirects `SIBLING_SCAN_ROOT` to an empty
isolated directory for the duration of each flow test, so a leftover
`TEST`-prefixed worklog (e.g. `/tmp/wlfields-test`) can never hijack the
synthetic id and mis-resolve the per-audit target root. Tests that exercise ownership
resolution (the launch-context suite) override the scan root and resolver with
their own patches.

**Timeout:** `CALL_PI_TIMEOUT`=2400s per Phase-2 Pi call (default; data-derived, see the Phase-2 budget contract below). Override with `--timeout SECONDS` or the `AUDIT_PI_TIMEOUT` env var (e.g. `AUDIT_PI_TIMEOUT=3600`). Precedence: `--timeout` flag > `AUDIT_PI_TIMEOUT` env var > 2400s default. Cumulative elapsed-time guard skips remaining child audits to prevent silent kill; the default scales with the number of active children (`110s` base + `1200s` per child — e.g. ~1,310s for a single child, ~12,110s for a 10-child parent), so multi-child audits with default settings attempt child auto-audits instead of silently degrading to parent-only. Override with an exact value via `--parent-timeout SECONDS` or the `AUDIT_PARENT_TIMEOUT` env var (e.g. `AUDIT_PARENT_TIMEOUT=3600`) to audit items with many children in one pass on harnesses whose bash tool allows longer runs. Precedence: `--parent-timeout` flag > `AUDIT_PARENT_TIMEOUT` env var > child-count-scaled default. When the guard does trip, each remaining child is recorded as `partial (budget exceeded)` — never a bare skip — with a diagnostic naming the elapsed time, the computed budget and the `--parent-timeout` / `AUDIT_PARENT_TIMEOUT` override, and a resumable checkpoint marker is written immediately (see the budget-exceeded contract below). On timeout, returns `unmet` with evidence "Pi model call timed out."

**Child Phase-1 screen budget (LP-0MSQ32S2M001EA74, right-sized by SA-0MVI3608M0080QLW):** lightweight child Phase-1 AC-review screens use a short per-call budget — default **1080 s**, configurable via `--child-screen-timeout SECONDS` (flag wins) or the `AUDIT_CHILD_SCREEN_TIMEOUT` env var. The default is **derived from measurement, not guessed**: on the 2026-10-21 reference run eleven child screens split into six completions (258/336/337/394/463/506 s) and five that landed exactly on the old 600 s cap, i.e. the unconstrained p95 (~506 s) sat only ~15 % below the cap and 45 % of screens capped out. The budget is `ceil(p95 x safety_factor)` with a documented **safety factor of 2** → `ceil(506 x 2) = 1012`, rounded up to 1080 s (~2.1x headroom), still far below the 2400 s Phase-2 budget. Re-derive on a new corpus with `scripts/measure_audit_performance.py --root ~/.audit_debug` (child row, p95 column → `ceil(p95 x 2)`). `PARENT_TIMEOUT_PER_CHILD` is kept **≥ the child budget** (1200 s) so the parent's cumulative guard never becomes the new starvation point; verified against the corpus at ≤ 5 % of screens landing on the cap (was 45 %).

**A capped screen is quarantined, never a silent judgement:** a screen that hits its budget returns the conservative `partial` verdict whose evidence names the budget and phase (*"Child screen reached its Phase 1 budget (1080 s, AUDIT_CHILD_SCREEN_TIMEOUT) before returning a verdict — QUARANTINED as partial (never met)"*), and the run increments `child_screen_timeouts` in `AUDIT_RELIABILITY_SUMMARY` so downstream consumers can exclude it rather than read a timeout as a model verdict. A screen that exceeds its budget never burns the full 2400 s. All Phase 2 calls (parent + child deep analysis) use the Phase-2 budget (2400 s).

**Phase-2 deep-analysis budget, derived from measurement (WL-0MW32YZP7005LZ5B, parent AC2/AC3; absorbs SA-0MV9J471W002LCE1):** the Phase-2 per-call budget is **2400 s (40 min)**, not a placeholder. The 2026-11-05 corpus (`python3 scripts/measure_audit_performance.py --root ~/.audit_debug --json`; 934 logs, 2,456 timing lines) measured the Phase-2 family:

| context | calls | p50 | p90 | max | calls at the 1800 s cap |
|---|---|---|---|---|---|
| `phase2_deep` | 476 | 288 s | 1085 s | 3600 s | 15 |
| `phase2_child` | 454 | 341 s | 1116 s | 2071 s | 10 |
| `verdict_reask` | 211 | 462 s | 1339 s | 2372 s | 6 |

The Phase-2 p90 is 1085–1116 s and **25 Phase-2 calls landed exactly on the old 1800 s ceiling**: 1800 s was under-sized for this family, not merely a saturation artefact. Applying the repository's derivation discipline (`ceil(p90 x safety factor 2)`, rounded) to the family p90 — rounded up to the next 100 s bucket (1200 s) — gives `ceil(1200 x 2) = 2400` s. Re-derive on a new corpus with `python3 scripts/measure_audit_performance.py --root ~/.audit_debug --json` (`phase2_deep` / `phase2_child` p90 columns → round up to the next 100 s, then x 2). Phase-1 screen budgets (1080 s) and the in-process stall-abort threshold (600 s) are unchanged, and the timeout diagnostic reports the **resolved effective** budget (a `--timeout 2700` run reports `timed out after 2700s`), never a hardcoded constant.

**Parent Phase-1 screen budget and quarantine (SA-0MVJ3Q662006RDJR):** the parent Phase-1 AC screen is the same structural *screening* call as a child screen (read the FILE SCOPE manifest, map each AC to a verdict), so it uses the same measured right-sized budget — default **1080 s**, configurable independently via `--parent-screen-timeout SECONDS` (flag wins) or the `AUDIT_PARENT_SCREEN_TIMEOUT` env var, with `--timeout` / `AUDIT_PI_TIMEOUT` still winning over both. Before this change the parent screen kept the full 1800 s Phase-2 budget, and the 2026-10-22 clean-room measurement (`SA-0MVI6VVC00029XO4`) showed it consuming the entire cap for a **single-item** audit and then driving a 1147 s `verdict_reask` — the `+1` of the N+1 structure that no child of the epic owned. On the 2026-10-23 corpus (482 parent screens) completions run p50 224.8 s / p90 906.3 s / p95 1232.9 s (contention-inclusive: the p95 is inflated by queue wait behind the saturated 2-slot proxy) with 16 calls landing exactly on the 1800 s cap, so the 1080 s screening budget covers ≥ 90 % of completions while converting the cap-bound remainder into fast quarantines. Re-derive with `scripts/measure_audit_performance.py --root ~/.audit_debug` (parent row, completions p95 → `ceil(p95 x 2)`; the screening-class value stays 1080 because parent and child screens are the same work).

**A capped parent screen is quarantined exactly like a capped child screen:** it returns `partial` with evidence naming the budget and phase (*"Parent screen reached its Phase 1 budget (1080 s, AUDIT_PARENT_SCREEN_TIMEOUT) before returning a verdict — QUARANTINED as partial (never met)"*) and increments `parent_screen_timeouts` in `AUDIT_RELIABILITY_SUMMARY`. A capped screen — parent, child, or batched — is **never** JSON re-asked and never retried on the full model: the second full-length call would be spent on the likeliest-to-fail case after the budget is already gone. A single-item audit therefore issues exactly **one** Phase 1 call (its parent screen), which is what bounds the ≤ 10 minute user story (SA-0MVJ3Q662006RDJR AC2/AC3).

**Budget baseline derivation (SA-0MU32T6O0001UALR):** the cumulative elapsed-time guard (`elapsed_guard`) previously used inconsistent ad-hoc values (~120s, 900s, 1500s, 3110s) across different runs. SA-0MU32T6O0001UALR introduced the `Per-call timing:` debug-log line (emitted by `_maybe_log_debug_info` for every Pi call) and the `_derive_budget_baseline()` helper that parses these lines to compute p50/p95 per phase context (e.g. `phase1_parent`, `phase2_deep`). The derived budget per phase is `p95 × BUDGET_SAFE_MARGIN_DEFAULT` (default safety margin 1.5 = p95 + 50 % headroom). The parent-process budget defaults to `PARENT_TIMEOUT_DEFAULT + N × PARENT_TIMEOUT_PER_CHILD` (110s base + 1200s per child, the per-child term kept >= the 1080 s child-screen budget — SA-0MVI3608M0080QLW), which is itself derived from the same timing data for consistency. The derived baseline can be used to right-size `--parent-timeout` / `AUDIT_PARENT_TIMEOUT` for future runs. Example timing line: ``Per-call timing: issue_id=SA-XXX context=phase2_deep elapsed_seconds=30.5 input_tokens=5000 ac_count=3 model=gpt-4``. The helper functions `_parse_per_call_timing_lines()` and `_derive_budget_baseline()` are available in `audit_runner.py` for one-time analysis.

**Budget-exceeded contract (SA-0MU32T6O0001UALR):** when the cumulative guard trips, each remaining child's ACs are represented by a single AC result with `text` `partial (budget exceeded)` and `verdict` `partial`. This is **fail-closed** — an unverified AC can never become `met` — and it replaces the old `unmet` "Skipped due to audit timeout. Manual audit required." placeholder that hid the cause. It is **distinct from a genuine `partial` code finding**: `partial (budget exceeded)` means "not evaluated", not "partially satisfied". The `evidence` names the elapsed time, the budget and the remediation, and the child dict carries `budget_exceeded: true`. Example diagnostic:

> Budget exceeded: child skipped after 837s total elapsed time (parent-process budget 1310s). The child's ACs were NOT verified; raise the budget via `--parent-timeout` or `AUDIT_PARENT_TIMEOUT` and re-run. A resumed run re-audits budget-exceeded children.

The check operates at two points in Phase 1 child orchestration (the pre-pass and the auto-trigger pass); at each trip the per-child checkpoint marker is persisted immediately so a killed run remains resumable.

**In-process stall abort (LP-0MSQ32S2M001EA74):** any single Pi call (Phase 1 or Phase 2) that produces no output/progress for ≥ `AUDIT_STALL_TIMEOUT` seconds (default 600 = 10 min) is aborted in-process inside `_call_pi` — the process is killed, a `_timeout` verdict with stall evidence is returned, and the existing `partial — manual review required` path is followed (no fabricated verdicts). This complements the external monitored-run stale-log abort (≥10 min), which remains as a backstop. **Admission-wait floor (SA-0MXXZO5Y200553MX):** when the headless-safe allow-list `local-preference` extension is actually loaded, the stall threshold is floored to `HERDR_LOCAL_ADMISSION_MAX_WAIT_S` (default 300 s) so a legitimate local admission wait is never misdiagnosed as a stall — see *Headless-safe extension allow-list and local preference* below.

**Parent-first child pass-through (default):** item audits run a **full parent-only audit first** — Phase 1 screens parent ACs only (no child AC screening) and Phase 2 parent deep analysis completes before any child audit is considered (SA-0MSKB6VJA005N43F). The parent verdict then drives the child pass-through:

- **Parent passes with no gaps** (all ACs `met`/`adjusted`, no blocking CQ findings) → children already in `in_review`/`done` **inherit passed** by virtue of the parent (zero child audits for them). Children in a pre-review stage (`idea`/`intake_complete`/`plan_complete`) are **never** inherited — they are audited independently and block parent closure. Children whose own content changed (content-fingerprint mismatch, Feature 1) are likewise never silently inherited-passed: they are audited (SA-0MUA4Q431008HIH0).
- **Parent has gaps** (`unmet`/`partial` ACs or blocking CQ findings) → only the child(ren) mapped to the gap files (via the Phase 1/2 file-scope manifest and child Key Files) receive full audits; unrelated children are not audited.
- Inherited/not-audited children are marked **explicitly** in the report (`Inherited from parent pass` / `Not audited (unrelated to parent gaps)`) — never silent.
- Verdict semantics are unchanged: a relevant not-ready child still blocks the parent (`Ready to close: No`).

`--audit-children` is the **explicit override** that forces the full per-child flow below regardless of the parent result.

**Child audit cascade (opt-in via `--audit-children`):** the recursive child-audit cascade — where a parent with unaudited children spawns a full child audit per child — is **OFF by default** (SA-0MSKB6V5Q007YDHE). A parent with children that lack fresh audits no longer implicitly spawns a cascade that can take hours. Enable it explicitly:

```bash
python3 ./scripts/audit_runner.py issue SA-123 --audit-children
```

- `--audit-children` forces the full per-child flow (override of the default parent-first pass-through): each child without a fresh audit is independently reviewed; children without fresh audits that stay not-ready block the parent, verdict semantics unchanged.
- `--max-child-audits N` (env `AUDIT_MAX_CHILD_AUDITS`) bounds the number of child audits a single run may auto-trigger (default: `5`).
- Children with a fresh valid audit (item-data-only content fingerprint unchanged + verdict present, LP-0MSQ32MF200675AR, SA-0MVIDI8E00063OOP) are **reused with zero pi calls** — no child Phase 1 screening, no child Phase 2 deep/batch entry — and their persisted verdict table appears in the parent report with a `Child verdict reused from <auditedAt>` marker. `--force` bypasses reuse: all children are re-audited. Children WITHOUT a fresh audit are audited exactly as before (cascade, cap, and verdict semantics unchanged); reused children are NOT re-persisted (their own audit is authoritative), and child audits persisted by the parent embed the content fingerprint so they stay reusable on future runs.

**Child-exemption snapshot / no-side-effect demotion (SA-0MUJAPC680078396):** a parent audit over a child whose content changed can re-screen that child as a side effect of the parent run. Before the fix, that re-screen could persist a `Ready to close: No` child audit and demote an already-`in_review` child to `open`/`plan_complete` (or surface it as `blocked` via `wl` dependency state); the parent's own closure decision — evaluated at report-assembly time against the **post-re-audit** child stage — then reported `Ready to close: No` even when every parent AC was `met`.

The runner now applies two jointly-required mechanisms:

- **Snapshot at audit start.** Before `_phase_children` runs, `_capture_exempt_children_snapshot()` records every child whose `stage` is `in_review` or whose `status`/`stage` is `completed`/`done` into `ctx.snapshot_exempt_children`. The parent's closure decision — the markdown path (`_assemble_issue_report`), the `--json` path (`_build_issue_json`), and the Phase 2 gate (`_has_phase1_blocking_issues`) — consults the shared `_child_is_exempt(child, snapshot_exempt)` helper, so a child that was exempt when the audit began stays exempt even if the side-effect re-screen demotes it. A parent whose own ACs are all `met`/`adjusted` is therefore not blocked by children that were exempt at audit start (AC1). Because both verdict paths share one helper, the markdown report and the JSON payload cannot drift.
- **No side-effect demotion.** The auto-triggered child process inherits the `AUDIT_CASCADE_AUDIT=1` marker (alongside `LIVE_REPO_GUARD_ACTIVE`). When such a cascade audit finishes with a `No` verdict **and** the child was already `in_review`/`done` at audit start, `_apply_terminal_lifecycle()` **restores** the captured pre-audit status/stage (assignee cleared) instead of demoting to `open`/`plan_complete` (AC2, AC4). A parent-triggered re-screen can never silently push completed/in-review work back into the actionable queue or cascade `blocked` states through the dependency chain.

Genuine blocking is preserved (AC3):

- A child that was pre-review (`idea`/`intake_complete`/`plan_complete`) at audit start is **not** in the snapshot and still blocks the parent's closure through the existing child-stage and child-verdict checks.
- A cascade re-audit of an already-pre-review child still demotes it (the suppression only applies to `in_review`/`done` original stages).
- An explicit, **independent** audit of an `in_review` child (no `AUDIT_CASCADE_AUDIT` marker) keeps the normal `No` → `open`/`plan_complete` demotion.

The existing `in_review`/`done` exemption, `inherited_pass` pass-through, deleted-child handling, content-fingerprint freshness/reuse, `--audit-children` opt-in semantics, and `--max-child-audits` cap are unchanged. Regression coverage lives in `skill/audit/tests/test_audit_runner_review.py` (`TestChildExemptionSnapshot`, `TestCascadeNoSideEffectDemotion`).

**Operator-attested green test run (`--green-run` / `AUDIT_GREEN_RUN`):** Some acceptance criteria are inherently execution-dependent — e.g. "Full project test suite passes with the new changes" — and the audit's read-only mandate forbids the runner (and its Phase 1/2 models) from executing the suite. Without external evidence such criteria can NEVER be verified inside the audit, so they always return `partial`. Operators should run the full suite via the [test skill](../../skill/test/SKILL.md) (`/skill:test` — run → triage → evaluate → loop until green) so the run is quiet-mode, triaged, and genuinely green. An operator who has verifiably run the full suite at the audited commit can then attest that fact and unblock those criteria:

```bash
python3 ./scripts/audit_runner.py issue SA-123 --green-run HEAD
# or with an exact sha
python3 ./scripts/audit_runner.py issue SA-123 --green-run <full-commit-sha>
# or via env var
AUDIT_GREEN_RUN=HEAD python3 ./scripts/audit_runner.py issue SA-123
```

Semantics:

- The value is an exact commit sha or the alias `HEAD` (resolved to the current HEAD sha). Precedence: `--green-run` flag > `AUDIT_GREEN_RUN` env var > unset.
- The value MUST match the audited HEAD (resolved via `git rev-parse HEAD`). A mismatch (or an unresolvable HEAD when git is unavailable) prints a clear error naming both shas and the run proceeds WITHOUT the attestation — execution-dependent ACs stay `partial`. The runner never silently accepts a mis-attested sha.
- When accepted, a **GREEN-RUN attestation block** is injected into the Phase 1 parent screening prompt, BOTH child Phase-1 screens (the per-child `_phase1_review_child_acs` screen and the opt-in batched `_phase1_review_children_batched` screen), and ALL Phase 2 prompts (`phase2_deep`, `phase2_child`, `phase2_batch`): the model MAY mark execution-dependent criteria (e.g. "full test suite passes") met based on the attestation, but MUST NOT execute the test suite or any other state-modifying command — the read-only mandate otherwise remains in force.
- The accepted sha is recorded in the persisted report as a `Green run attestation: <sha>` line near the `Ready to close:` header, so the report remains auditable.
- **The runner never executes the test suite.** The attestation is external, operator-provided evidence; a false attestation is an operator/process violation the runner cannot detect — the operator is responsible for attesting truthfully and only for commits whose full suite they have actually run green.
- Without an attestation, execution-dependent ACs remain `partial` and block closure exactly as before — this flag only adds an evidence path, it never relaxes the default read-only behaviour.

**Automatic full-suite verification (read-only test cache):** The runner can also verify execution-dependent criteria automatically — without any operator attestation — by consuming a green full-suite run from the per-repo test cache (`../test_cache.py`, SA-0MSGNUWQ9002LSMS / SA-0MSGN5OJ4002OZKY). When a full-suite run was cached green at the audited git state, the runner looks the cached result up **read-only** via `query_cached()` — which never executes anything — and, when EVERY suite command (pytest + the node suite dirs that exist in the target repo) has a cached entry with exit code 0, injects an **AUTO-VERIFIED GREEN RUN** block into the Phase 1 parent prompt, BOTH child Phase-1 screens (per-child and opt-in batched — so a child's execution-dependent AC is judged on the same verified evidence as the parent's, LP-0MVO35BF90021QY6), and ALL Phase 2 prompts. **The audit accepts GREEN cached evidence at a matching git state with no practical time bound (`AUDIT_CACHE_TTL_SECONDS`), not the generic 2h used elsewhere:** the dev-push pre-push hook and the `ship` release gate run the full suite at the exact pushed/merged git state, so the audit reuses that gate-produced evidence instead of re-running the suite — however old the entry, including for items pushed long ago, re-audits, and audits at a HEAD that has since advanced (SA-0MVECQUGF0064U81, SA-0MVEJI9US). The git-state key guarantees the tree is byte-identical, so code identity is proven; environment drift is covered by the dev-push gate and the `ship` release gate rather than by the wall clock. Non-zero-exit entries are never extended (short 5-min TTL, see below). The model MAY then mark execution-dependent criteria (e.g. "full test suite passes") met based on the verified cached result, and the sha is recorded in the persisted report as an `Automatic green run evidence: <sha> (cached full-suite run)` line near the `Ready to close:` header.

**Suite-command set is repo-aware (SA-0MSJELL44009XYIL):** `full_suite_commands()` emits a node command only for suite dirs that exist under the target repo (`tests/node`, `tests/cli`, `tests/unit`; missing dirs are skipped). A repo without `tests/node` (e.g. ContextHub's vitest-only layout) is therefore never asked about a phantom `tests/node` command that could only fail — auto-verification works for any layout instead of being structurally impossible.

**Herdr package-suite verification (WL-0MVHP5NTU009PA3I / SA-0MW133H3P008TNPQ):** the herdr package suite is deliberately **not** part of the canonical full suite (ContextHub producer decision WL-0MVFZVIA50062TJ8); it is a separate, opt-in profile recorded under independent cache keys (`run_tests.py --type herdr` → `test_type="herdr"`, `--group herdr` → `test_type="group:herdr"`). Before this change that made herdr-suite evidence invisible to the audit, so a herdr-only change always needed operator attestation. Now, when a work item's **resolved touched files include a `packages/herdr/**` path** (committed paths plus Key Files, `_resolve_touched_files`), the audit queries the cache read-only under **both** keys with the same no-practical-time-bound acceptance (`AUDIT_CACHE_TTL_SECONDS`) and injects a **HERDR SUITE GREEN RUN** block when at least one profile is green at the audited HEAD (every command of the profile exits 0, every entry `scope="full"`). The block is appended to the same evidence text threaded into the parent Phase-1 screen, both child Phase-1 screens and every Phase 2 prompt, and states explicitly that it lets the model mark a criterion **about the herdr package suite** met but **never satisfies a "full test suite passes" AC** — that still requires a `--type full` / `scope: full` entry, and the full-suite classifier is unchanged (AC2). The path is read-only (it never executes the herdr suite); a miss, red, changed-scope, empty-profile or cache error yields no evidence with a diagnostic (fail-open partial), and a non-herdr item never queries the herdr keys. The sha is recorded in the persisted report as `Herdr suite evidence: <sha> (cached herdr package-suite run)`.

Semantics:

- **No flag needed** — the automatic path is always attempted when no `--green-run`/`AUDIT_GREEN_RUN` attestation is present, and a valid operator attestation takes precedence (the automatic path augments rather than replaces SA-0MSGLAVCZ002LVZ4).
- **Fail-closed with a diagnostic:** a cache miss, a non-zero (or timed-out) cached run, a partially cached suite set (e.g. pytest but not node), an unresolvable HEAD, or any cache/infra error yields NO evidence — execution-dependent ACs stay `partial` (never crashes, never fabricates a green verdict). When verification fails, the runner prints a clear diagnostic to stderr that distinguishes a **cache miss** (`no cached full-suite run for '<cmd>' at HEAD <sha>`) from a **failed run** (`cached full-suite run for '<cmd>' exited non-zero (<code>)`), counts the unverifiable commands, and states the remedy: run the full suite once at the commit (`/skill:test` or `run_tests.py --force`) to populate the cache, then re-audit — or attest manually with `--green-run HEAD`.
- **Never-block guarantee + auto-execution (F3/F4, SA-0MSTN5KRF0097TVP / SA-0MSTN8CWM003AAU9):** the old pre-flight hard gate (SA-0MSQ72BVV0011SRU) was removed — the audit NEVER exits with a hard block solely because it cannot run tests (no cache, no test runner, no configured suite commands, execution impossible). On a cache **miss** (no green cached full-suite run at HEAD and no `--green-run` attestation) the runner AUTO-EXECUTES the repo's actual suite via the test skill (`run_tests.py` / `full_suite_commands`, per-command timeout `AUDIT_TEST_SKILL_RUN_TIMEOUT` default 600s, `run_cached(force=True)` so the per-repo cache is refreshed for subsequent read-only audits). A green executed run injects a **TEST-SKILL GREEN RUN** block; a red run is fail-open — no block, execution-dependent ACs stay `partial` with failure evidence, and the audit continues. Every other failure mode (red/error/empty cache states, unresolvable HEAD, empty command set) degrades to a fail-open `partial` verdict with a clear diagnostic. Operators can suppress auto-execution with `--no-execute` / `AUDIT_NO_EXECUTE=1` (fail-open partial, no execution); `--run-tests` remains the explicit override that executes on ANY non-green state. Verification order for execution-dependent ACs: read-only cache → auto-execute → partial with documented reason. **Long suites:** the default per-command timeout is 600s (module constant `AUDIT_TEST_SKILL_RUN_TIMEOUT`); suites that need longer (e.g. TCE's ~16-min `npm test` — see the F5 acceptance proof, SA-0MSTNCI6500879CD) MUST raise it via the `.pi/test-config.json` `timeoutPerCommand` field (F2 AC1) — otherwise the auto-execution times out and the run fails open partial (never blocks, but the evidence is lost). Note: `AUDIT_TEST_SKILL_RUN_TIMEOUT` is a code constant, not an env var — the extension file is the only runtime override.
- **Read-only by construction (except F3 auto-execution):** `query_cached()` executes nothing, so the read-only cache-verification path never runs the suite — the audit's read-only mandate is preserved for every non-executing path. The cached run must match the audited git state exactly (HEAD sha + working-tree fingerprint) and be a green entry at any age (`AUDIT_CACHE_TTL_SECONDS` is unbounded — matching git state is the code-identity proof), so the evidence is a genuine full-suite result at the audited commit. The suite is executed ONLY by the F3 auto-execution path (cache miss) or the explicit `--run-tests` override; `--no-execute` / `AUDIT_NO_EXECUTE=1` restores strict read-only behaviour for the whole audit. **The F3 execution is paced (SA-0MUJK94QN0015925):** the runner passed to `run_cached` is `run_tests.paced_runner()`, so a real execution acquires the shared `"test"` semaphore (ceiling `TEST_MAX_CONCURRENCY`, bounded wait `TEST_LOCK_TIMEOUT`) before spawning — nested / concurrent audit-triggered runs are bounded by the same host-wide ceiling as `run_tests.py` instead of running unbounded. On saturation the run fails open with a clear notice (`suite execution error: test concurrency slot busy …`), never a hang or an unbounded cascade.
- **Nested-suite recursion guard (SA-0MUG47DYG006TV40):** the F3 auto-execution **stands down** when an outer test-suite run already owns the checkout — signalled by the existing `LIVE_REPO_GUARD_ACTIVE` marker (`skill/test/scripts/run_tests.py` sets it while it owns the checkout; `skill/shared/live_repo_guard.py` consumes it so nested pytest/`run_tests.py` stand down). `audit_runner._suite_run_in_progress()` consults the marker before executing, and the child-audit spawn merges `LIVE_REPO_GUARD_ACTIVE=1` into the child process environment. **Why it exists:** an audit test that spawns a real child audit (`subprocess.run([... "audit_runner.py", "issue", …])`) could otherwise cascade — child audit hits a cold cache → F3 auto-executes the full suite → the same test re-runs → another child audit → … until the outer timeout (observed 1500s+, 19–50+ nested processes). The per-run child cap (`--max-child-audits` / `AUDIT_MAX_CHILD_AUDITS`, default 5) is per-process and cannot bound this cross-process depth. Stand-down is **fail-open**: the nested audit leaves execution-dependent ACs `partial` with a clear diagnostic (never a degraded "met" verdict) and returns promptly. Standalone production audits (no outer suite run) keep F3 behaviour unchanged; `--run-tests` is the explicit operator override and still executes. Audit tests that reach the child-audit subprocess **must mock `audit_runner.subprocess.run`** so no real child is spawned (see `TestChildPersistFailureFatal._run_with_child` and `TestCascadeBoundedRecursionGuard` for the pattern; `skill/shared/test-writing-guidelines.md` documents the convention).
- **Failed runs expire fast (SA-0MSJELL44009XYIL):** cache entries with a non-zero exit use a short 5-minute TTL, so a transient infra failure is never re-served as a current result — a stale red entry degrades to a miss and re-execution instead of blocking auto-verification indefinitely (this is the only time bound; green entries are unbounded).
- **Workflow:** the dev-push pre-push hook / `ship` release gate produce a green cached full-suite run at every pushed/merged commit (or run the suite once via the [test skill](../../skill/test/SKILL.md): run → triage → evaluate → loop until green), then audits at the same git state (any age) automatically verify execution-dependent ACs without re-running the suite. This removes the manual attestation step — and the F3 re-execution — for gate-produced evidence (e.g. the herdr downtime worker's auto-audit dispatches).

**Auto-invoked test skill (`--run-tests`, SA-0MSJELSWS002UF60 / F3 SA-0MSTN5KRF0097TVP):** environments that authorise test execution during audits can rely on the runner executing the suite for them:

```bash
python3 ./scripts/audit_runner.py issue SA-123 --run-tests
```

- When no `--green-run`/`AUDIT_GREEN_RUN` attestation is present AND the read-only cache holds no green full-suite run at the audited git state, the runner **invokes the test skill** (the `run_tests.py` machinery) to execute the full project test suite in quiet mode, triage any failures per the test skill, and refresh the per-repo cache. When the executed run is green, a **TEST-SKILL GREEN RUN** block is injected into the Phase 1 parent prompt, BOTH child Phase-1 screens (per-child and opt-in batched), and ALL Phase 2 prompts, the sha is recorded in the persisted report as `Test skill run evidence: <sha> (executed full-suite run)`, and execution-dependent ACs MAY be marked met — no operator round-trip needed.
- **ON by default on a cache miss since F3 (SA-0MSTN5KRF0097TVP):** the `--run-tests` flag is now redundant on the miss path — the runner auto-executes by default. The flag remains the explicit override that executes on ANY non-green state (red/error/empty) and is itself overridden by `--no-execute` / `AUDIT_NO_EXECUTE=1` (strict read-only). Environments that forbid test execution during audits should pass `--no-execute` / set `AUDIT_NO_EXECUTE=1`; execution-dependent ACs stay `partial` with a documented reason.
- **Clear log lines (AC3):** the runner prints when the test skill is invoked (`Invoking test skill (run_tests.py) — suite execution: executing the full project test suite at <cwd> in quiet mode...`) and what it returned (`Test skill run completed: success=... commands=... failures=... triaged=... notice=...`).
- **Failures are triaged, never silently ignored (AC4):** each structured failure record from the executed run is passed to the triage helper (`check_or_create.py`), which links/creates a critical `test-failure` work item for the failing test — exactly the test skill's run → triage discipline. The audit then completes fail-closed with no green evidence.
- **Fail-closed:** a non-green executed run (failures, non-zero exit, timeout, missing binary) yields NO evidence — execution-dependent ACs stay `partial` and the audit completes normally (never crashes, never fabricates a green verdict).
- A green cache hit at the audited state short-circuits the invocation entirely (the suite is only executed when the cache cannot satisfy the evidence).

**Audit Scope in the report (LP-0MVZ6R5H8007NYLR):** every persisted
report carries a `## Audit Scope` section in its header-metadata block
(alongside the green-run evidence lines, before `## Summary`) naming **both**
the resolved **code root** and the **worklog root**:

```text
## Audit Scope

Code root: /path/to/code-repository
Worklog root: /path/to/worklog-owner
Actually read root: /path/to/code-repository
Git top-level: /path/to/code-repository
Source listing: docs, skill, src, tests
```

- **Code root** is `_AuditContext.per_audit_project_root` — the explicit
  `--code-root` / `AUDIT_CODE_ROOT` value when given, else the default
  owning-project root (the launch checkout when it is the same git
  repository). **Worklog root** is the parent of the resolved worklog store
  (`.worklog`), i.e. the project whose worklog holds the item; it is
  independent of the code root.
- **Actually read attestation (WL-0MX8WKFOG0056BZF AC1):** `Actually read
  root` is the per-audit target root the model session was pinned to
  (`_call_pi` passes `cwd=`), `Git top-level` is `git rev-parse
  --show-toplevel` run from that root, and `Source listing` is a bounded
  `_project_top_levels` (git-tracked top-level entries) listing captured from
  it. This proves the evidence came from the audited tree — a contaminated
  read shows the wrong top-level listing — rather than only restating the
  configured root. All three degrade to explicit `<unavailable>`/`<empty>`
  markers on git failure so the report never lies by omission.
- **Emitted on every persisted report**, including default (owning-root)
  audits — a reader must be able to tell which repository the evidence came
  from, and a cross-repo run is exactly the case where nobody remembers to
  check for a flag.
- **Emitted before `persist_audit()`** (assembly-time), so it lands in the
  persisted report — not merely in stdout. The section is the single intended
  report delta for a same-repo run; the file-scope manifest, HEAD attestation
  and verdict are byte-for-byte unchanged (`TestSameRepoCodeRootByteForByte`).
- **Recorded-scope read/compare helpers (WL-0MXMR0W88007BG61):**
  `_extract_recorded_audit_scope` reads the `Git top-level:` value back out of
  a persisted report's `## Audit Scope` block — only a line *inside* the
  section counts, and a legacy report with no block, an unparseable block, an
  empty value or the `<unavailable>` marker reads as "not recorded"
  (`None`). `_same_audit_scope` compares a recorded top-level with a current
  root by **repository identity** (`git rev-parse --git-common-dir` via
  `_same_git_repository`), never by a `--show-toplevel` string: a worktree of
  the audited repository compares equal to its main checkout in both
  directions, while two unrelated checkouts, a vanished root or any git
  failure compare `False` (fail stale). Both helpers are read-only and cheap
  (at most one local git query per side, no `wl` invocation, no persistence,
  no model call), and the `audit_show_response(..., scope_top_level=…)`
  fixture models a matching path (the default sentinel), a different path,
  `None` (no block) and `"<unavailable>"`. **Wired into the freshness gate:**
  `_check_audit_freshness` takes an optional `current_scope` and treats a
  scope mismatch or an unrecorded scope as stale (WL-0MXMR0X9S002BMLC);
  `_phase_gate` takes that decision before the F3 suite resolution
  (WL-0MXMR0YMH0051QMK). The scope component and its fail-safe rules are
  documented in [Freshness Gate](#freshness-gate) above.
- **Diagnostic, not a verdict:** the section records scope; it never affects
  the `Ready to close:` header or any AC verdict. A cross-repo report whose
  scope names the code repository is distinguishable from a mis-scoped one
  whose scope names only the worklog owner.
- **Unresolved-scope statement (WL-0MXMR5V4C005IIDD):** a report must never
  read as *correctly scoped* by omission, so when the scope could not be
  verified the section gains one additive trailing line beginning
  `Scope verification: could not be verified — …` and naming every reason
  that applies:
  - the worklog root is unresolved (the consequence-free
    `Worklog root: <unknown worklog root>` line);
  - the merge gate resolved no commits or branch for the item **and** no
    touched file resolves inside the audited root (nothing ties the item to
    the repository being read);
  - `N of M` touched file(s) are absent from the audited root (at most five
    paths named, the remainder counted as `(+K more)`).

  The absent/merge-gate facts are the **structured** signals the
  scope-evidence guard recorded (`_AuditContext.merge_gate_no_evidence`,
  `scope_touched_total`, `scope_touched_absent`) from its single
  touched-file resolver call, so the report never spends a second git call
  and never disagrees with the guard that let the run proceed. The statement
  is **additive only**: `Code root:`, `Worklog root:` and the actually-read
  attestation stay byte-identical and in order, a fully-evidenced run emits
  nothing (no report noise), and it never changes the verdict or exit code
  (the guard alone aborts, with `Audit scope error`). Built by
  `_unresolved_scope_statement`; covered by
  `skill/audit/tests/test_audit_report_audit_scope.py`
  (`TestUnresolvedScopeStatement`).
- Parsed by the report-format contract test
  `skill/audit/tests/test_audit_report_audit_scope.py`
  (`TestPersistedReportAuditScope`).

**Reproducible verdicts and evidence scope (WL-0MX8WKFOG0056BZF):** a
failing verdict must be reproducible and must never cite another repository's
sources. Three deterministic guarantees back this, with the regression
fixture in `skill/audit/tests/test_audit_runner_reproducible_verdict.py`
(the incident evidence cited `~/projects/tce-the-rising/src/…`, a sibling
project reached only through the runner's launch checkout):

1. **Model session pinned to the audit root (AC1).** `_call_pi` spawns `pi`
   with `cwd=<per-audit target root>` (published as `_ACTIVE_AUDIT_ROOT` by
   `_phase_gate`). Without it the session inherits the runner's launch
   directory, so relative prompt paths and the session's own `ls`/`read`
   resolve against the wrong checkout. Outside a run (`_ACTIVE_AUDIT_ROOT is
   None`) `cwd` is not overridden, preserving direct/unit-caller behaviour.
2. **Existence probes fail closed (AC2).** `_path_is_outside_root(path, root)`
   judges a path **outside** the audited repository root using `git rev-parse
   --git-common-dir` (via `_same_git_repository`), so a worktree of the same
   repository or an explicit `--code-root` counts as *inside*. It is applied
   by `_filter_existing_paths` for an explicitly supplied project root, and
   its historic cwd-relative `Path(path).exists()` fallback is removed — a
   ghost path is never admitted from the launch checkout. Evidence that cites
   an out-of-root path is rejected, never silently reported as `unmet`.
3. **A residual contaminated verdict is bounded (AC3).** The ship audit gate
   (`skill/ship/scripts/check-audit-gate.js`) normally blocks a content-fresh
   `Ready to close: No` immediately. When the verdict's evidence cites a
   repository-external path (`evidenceCitesExternalRepoPath`), the gate
   re-runs the audit **once** (bounded by the shared remediation budget,
   skipped under `--skip-audit-remediation`) and reports **both** verdicts
   before blocking — a single contaminated `No` can no longer silently block
   a release or cost a manual re-audit cycle. The placement is the gate (not
   the runner) per the work item's documented assumption, reusing the existing
   tested remediation path.

**Concurrency:** `--max-concurrency N` bounds the number of concurrent pi/audit subprocesses host-wide. Precedence: `--max-concurrency` flag > `AUDIT_MAX_CONCURRENCY` env var > live proxy slot status > 6 static default. When no explicit request is present the ceiling is **derived from the live proxy slot capacity** (`/llama/local/status` → `max(1, min(available_slots, total_slots))`) so a 2-slot proxy never queues six pi sessions behind two slots (SA-0MVF1NKZQ009P3ZG AC3): six concurrent pi sessions used to queue behind two slots and the queue wait was charged against each call's own timeout budget, inflating p90 and pushing calls onto their 600 s/1,800 s caps. The derivation is fail-open and logged once per run (`Audit ceiling: ceiling=<N> source=<cli|env|slots|static> available_slots=<N> total_slots=<N>`) so the decision is observable in the audit log. An explicit `--max-concurrency` or `AUDIT_MAX_CONCURRENCY` is authoritative and is never silently overridden by slot discovery; an invalid env value warns and falls back to the static ceiling. The host-wide `issue` ingress cap (`AUDIT_MAX_HOST_AUDITS`, default 6) separately bounds independently launched `audit_runner.py issue` processes. Both defaults were right-sized to the host's measured audit-slot capacity (SA-0MUSZJRB9006ZCHE): the F7 harness (`skill/shared/validate_fanout.py`) showed the old ingress cap of 3 was the binding constraint on concurrent audits, and 6 (= 2x the 3-slot local LLM proxy pool) drains bursts with a batch-attributable load delta <= 1.63 and no swap growth on the 16-core host. Each pi launch holds one audit slot; when the ceiling is saturated the launch **waits on a shared bounded priority queue** (SA-0MTG5RYH8005RQNM) instead of failing fast: it enqueues a ticket at its work item's priority (critical > high > medium > low; missing/unknown priority defaults to medium), and is admitted in priority order (FIFO within a tier) as slots free up. The total wait for admission + slot is bounded by `AUDIT_QUEUE_TIMEOUT` (default 90s); `AUDIT_LOCK_TIMEOUT` now bounds only each individual semaphore attempt inside the admission poll (default 0s = immediate retry). Log lines (`Audit slot acquired: queued_at=<ts> priority=<level> queue_position=<N> dequeued_at=<ts> wait_seconds=<N> ticket=<id>`) make queue behaviour observable from stderr (AC4). If the bound is exhausted the audit still completes gracefully with the `unmet` evidence "Audit concurrency limit reached" (bounded, never fail-fast). Queue/admission and downtime-gate metrics are collected read-only by [`skill/shared/audit_gate_metrics.py`](../../skill/shared/audit_gate_metrics.py) (a pure-Python metrics collector); its host measurements and the keep-the-gate recommendation are recorded in [`downtime-idle-gate-evaluation.md`](downtime-idle-gate-evaluation.md) (SA-0MTG5UPBR0028K50).

**Provider-error retry:** Pi calls that end in a provider error (`stopReason: "error"` / `errorMessage` on the last assistant message of `agent_end`, e.g. Local Proxy `finish_reason: error`) are retried automatically up to `_PI_MAX_RETRIES` (2) times with linear backoff (`_PI_RETRY_BACKOFF_SECONDS` = 2 s, growing 1x, 2x per retry attempt). The backoff is **slot-aware** (SA-0MW0LROWQ000JVTM): the concurrency slot is released before the backoff sleep and re-acquired through the priority queue afterwards, so parallel audits never retry-storm a saturated proxy pool while one item backs off. Timeouts and unparseable-but-otherwise-healthy responses are NOT retried. If a provider error persists after retries, ACs fall back to `partial` with evidence like "Pi provider error: <errorMessage> — criterion could not be evaluated." rather than the misleading "Pi model output could not be parsed" message, so operators can distinguish a transient model outage from a genuine parse failure.

**Actionable provider-error evidence (SA-0MW0LROWQ000JVTM AC2):** an exhausted provider-error path never surfaces as a bare `Connection error.` line. `_provider_error_evidence` assembles a stable, greppable diagnostic naming every field an operator needs to act:

```text
Pi provider error: <message>. Provider: <model>. Phase: <phase>. Attempts: <n>. Elapsed: <x>s. Manual review required. Remediation: re-run when the proxy pool has capacity, or set AUDIT_MAX_CONCURRENCY=1 to serialize concurrent audits, or re-run with --force.
```

The `Pi provider error: <message>` prefix is preserved for downstream consumers (the JSON payload's provider-error count greps it), `<phase>` is the `_phase_label(context)` name (`Phase 1 parent screening`, `Phase 1 child screening (<id>)`, `Phase 2 deep analysis`, `Phase 2 child deep analysis`, `Phase 2 batched deep analysis`), and `Attempts`/`Elapsed` reflect the retries actually made and the wall-clock duration including them.

**Size-aware provider-error diagnosis (SA-0MWXYCG1R003ZWVT):** the prompt is measured **before** launch (`_measure_prompt`: `prompt_bytes = len(prompt.encode("utf-8"))`, `prompt_tokens_est = ceil(prompt_bytes / 4)`), so a failing call reports its size even when the provider stream carries no usage block. When the size is known, the evidence adds `Prompt size: <bytes> bytes (~<tokens> estimated tokens).` and a `Cause:` line, and the remediation follows the classified cause:

- `context_overflow` — the measured prompt is at/above `_PROMPT_SIZE_OVERFLOW_TOKENS_EST` (4,000 estimated tokens, documented against the measured 2026-11-24 incident prompt: 19,478 bytes ≈ 4,870 estimated tokens, versus ordinary prompts at ~2,000 bytes ≈ 500 tokens), or the message itself names a context/size limit. The remediation is size-aware (deep-analyse children individually or in smaller batches, trim the description / persisted audit-report block, or use a larger context window) and the capacity-only clause is deliberately **not** emitted.
- `prompt_shape` — the message names a malformed/unparseable request or response, or an otherwise-unrecognised error exhausted more than one attempt in under `_PROMPT_SHAPE_FAST_FAIL_SECONDS` (1 s), which is an instant rejection of the request shape, not contention.
- `capacity` — a proxy/slot/transient message (`connection`, `rate limit`, `429`/`502`/`503`/`504`, `unavailable`, `overloaded`, `timeout`, `capacity`) or any unrecognised ordinary-size failure keeps the existing slot/concurrency remediation verbatim.

Classification (`_classify_provider_error_cause`) applies a fixed precedence: (1) a known prompt size at/above `_PROMPT_SIZE_OVERFLOW_TOKENS_EST` → `context_overflow`; (2) a message naming a context/size limit → `context_overflow`; (3) a message naming a malformed/unparseable request or response → `prompt_shape`; (4) a proxy/slot/transient message → `capacity`; (5) an otherwise-unrecognised failure that exhausted more than one attempt in under `_PROMPT_SHAPE_FAST_FAIL_SECONDS` (1 s) → `prompt_shape`; (6) otherwise → `capacity`. The code comments on `_PROMPT_SIZE_OVERFLOW_TOKENS_EST` (the measured limit and its incident provenance) and `_classify_provider_error_cause` (the precedence) in `audit_runner.py` are the authoritative in-code description.

The measured size is threaded from the `_call_pi` result through every evidence site (`phase2_deep`, `phase2_child`, the Phase 1 screens and the batch fallback, which prints its own measured-size warning before deferring to the per-call path). The diagnosis is evidence-only: no prompt or acceptance criterion is truncated, the bounded retry policy (`_PHASE2_MAX_RETRIES = 1`, slot-aware backoff) is unchanged, and verdict semantics/report format are untouched.

**Bounded JSON re-ask (SA-0MU32TCFM003B78I / SA-0MVI6VNDF001VE1S):** the Phase 1 parent/child screens and Phase 2 parent/child deep-analysis prompts are JSON-first — a strict **JSON contract** instruction is carried on the **first** call of every JSON-expecting phase: ``Return ONLY a single valid JSON array and nothing else: no prose before or after it, no Markdown code fences, and no trailing comma before a closing ']' or '}'``, with the ``index``/``verdict``/``evidence`` schema restated. Historically the strict schema was only on the re-ask, so a first response that used a fence or a trailing comma paid for a second full-length call (p50 461 s). The extractor tolerates leading/trailing prose, complete Markdown code fences, and — new — **trailing commas outside string literals** (a common model formatting slip; repaired in-place without reinterpreting values). When a response still cannot be parsed into an index-bearing verdict array, the runner issues **exactly one** bounded "[JSON RE-ASK] return only the JSON array" call, observable under the `verdict_reask` context, counted in the reliability summary as `verdict_reasks`, and bounded by the per-call timeout, before falling back to the conservative `partial` verdict. A persistent failure therefore never becomes `met`/`Yes`; the re-ask only recovers a usable array when the model can re-emit it. Genuine parse failures in the 48-day SorraAgents corpus were 7/272 (2.6%), dominated by empty/narrative/truncated responses that the re-ask targets.

**Context reduction:** every Pi call (`_call_pi`) runs with `--no-context-files --no-skills`, in both tool-enabled and tool-less modes. Audit prompts are fully self-contained — they carry the read-only mandate, JSON output format, FILE SCOPE manifest, SCANNING block, and criteria — so the global+project AGENTS.md load (~40KB, byte-identical duplication) and the skills section (~7KB) are dropped from each session's static context, cutting per-call startup from ~49KB (~12.3K tokens) to ~2KB. Prompts must never depend on AGENTS.md or skill descriptions: that is an invariant of this skill (context-reduction item SA-0MSISKM8F004NW1U).

**Headless-safe extension allow-list and local preference (SA-0MXXZO5Y200553MX; docs SA-0MXXZOL01007K5BL):** alongside `--no-extensions`, `_call_pi` carries exactly one explicit `-e` — the ContextHub `local-preference` extension resolved through `HERDR_CONTEXTHUB_ROOT` via `shared.headless_extensions.resolve_local_preference_extension` (header injection + bounded admission deferral; it registers **no** `turn_end` hook, so the boundary crash that motivates `--no-extensions` — SA-0MUY9PYBD009Y7J5 — cannot recur). `--no-extensions` disables extension *discovery* only; the explicit `-e` pair is additive. **Fail-open:** when `HERDR_CONTEXTHUB_ROOT` is unset or the declared checkout lacks `packages/tui/extensions/local-preference/index.ts`, the pair is skipped (logged) and the isolation flags are preserved either way — a missing checkout is never a hard failure. No `turn_end`-registering module (Worklog recovery/leaked-tool-call, `proxy-sse-signals`) may ever join this command (`FORBIDDEN_HEADLESS_EXTENSION_MARKERS`). **Behaviour:** with `HERDR_LOCAL_PREFERENCE=local-preferred` in the runner environment, every audit call's provider requests carry `X-Local-Preference: local-preferred` (proxy logs `local_preference_resolved preference=local-preferred ... session=<pi session id>`); unset or `remote-ok` stays headerless/`remote-ok` — byte-identical to the pre-feature request path. **Budgets:** the extension defers a `local-preferred` call's requests by at most `HERDR_LOCAL_ADMISSION_MAX_WAIT_S` (default 300 s) per request with no pi output; the stall-abort threshold is therefore floored to that bound *only when the extension is loaded* (no extension → the operator's `AUDIT_STALL_TIMEOUT` is honoured untouched), and the per-call budgets (1,080 s screens / 2,400 s deep, `CALL_PI_TIMEOUT`) already subsume it. The wait also removes the 429 provider error the retry budget would otherwise consume attempts on. The worktree-confinement extension is driven-children-only and never rides an audit call. Pinned hermetically by `tests/test_audit_runner_core.py` and `tests/test_headless_extensions.py`; rollout notes in [`docs/dev/local-preference-rollout.md`](local-preference-rollout.md).

**Per-call timing instrumentation:** Every Pi call (`_call_pi`) records its wall-clock duration via `time.monotonic` and attaches `elapsed_seconds` to the returned result dict (all return paths, including timeouts and provider errors). `_call_pi_and_maybe_log` emits a per-call timing line to stderr in the form:

```text
Per-call timing: issue_id=<id> context=<context> elapsed_seconds=<seconds>
```

where `<context>` is the call type (e.g. `parent`, `phase2_deep`, `phase2_child:<i>`, `child:<id>`, `project`). This establishes a performance baseline for Phase 2 deep analysis (N+1 sequential agent-mode calls: one parent + one per active child) and makes regressions visible. **The committed measurement harness** [`scripts/measure_audit_performance.py`](../../scripts/measure_audit_performance.py) parses these lines across the `~/.audit_debug` corpus and prints the per-context latency table (calls, total, p50, p90, max, count-at-budget); the pinned snapshot, the single-item **audit wall-clock regression gate (≤ 10 minutes on a healthy, idle proxy)** and the reproduction command are recorded in [`audit-performance-baseline.md`](audit-performance-baseline.md) (SA-0MVI6VET100337TW). The same `elapsed_seconds` value is written into `--debug-log` JSONL entries alongside `issue_id`, `context`, `provider_error`, and the parse-outcome fields `reason` / `parse_ok` (see the reason taxonomy below).

**Prompt-size measurement (SA-0MWXYCEU800148UB):** `_measure_prompt` measures the outgoing prompt **before** the pi subprocess is launched, so the size is known even on a provider-error return whose stream carries no `agent_end` usage block (where the stream-derived `input_tokens` is necessarily absent). The measured fields are:

- `prompt_bytes = len(prompt.encode("utf-8"))` — exact UTF-8 byte length;
- `prompt_tokens_est = ceil(prompt_bytes / _PROMPT_BYTES_PER_TOKEN_EST)` with `_PROMPT_BYTES_PER_TOKEN_EST = 4` — a deterministic size *signal*, not a billed token count (it matches the C1 fixture's `estimate_prompt_tokens` contract).

The fields are threaded through every path from the `_call_pi` result:

- **Timing line** — appended after `input_tokens` (when present), so a full Phase-2 line reads `… elapsed_seconds=<s> input_tokens=<n> prompt_bytes=<b> prompt_tokens_est=<t> ac_count=<N> avg_ac_elapsed_seconds=<s/N> model=<m>`, while a failing call that emitted no usage block still carries `prompt_bytes`/`prompt_tokens_est` (with no `input_tokens`). An operator can compare a failing prompt's size with a succeeding one from the timing line alone.
- **Debug-log JSONL** (`--debug-log`) — each entry carries `prompt_bytes` and `prompt_tokens_est` alongside `elapsed_seconds`, `input_tokens`, `issue_id`, `context`, `provider_error`, `reason` and `parse_ok`.
- **Provider-error evidence** — the `Prompt size: <bytes> bytes (~<tokens> estimated tokens).` line, documented under *Size-aware provider-error diagnosis* below.

**Per-AC latency (Phase 2, LP-0MSQ32WM5000NCB7):** Phase-2 call sites pass the AC count to `_call_pi_and_maybe_log`, so the timing line additionally surfaces per-AC latency for the deep-analysis contexts (`phase2_deep`, `phase2_child:<i>`, `phase2_batch`):

```text
Per-call timing: issue_id=<id> context=phase2_deep elapsed_seconds=<seconds> input_tokens=<tokens> prompt_bytes=<b> prompt_tokens_est=<t> ac_count=<N> avg_ac_elapsed_seconds=<seconds/N>
```

- `ac_count=<N>` — number of acceptance criteria covered by the call (`len(ac_results)` for the parent, `len(child_acs)` per child, total indexed AC count for the batch).
- `avg_ac_elapsed_seconds=<elapsed/N>` — elapsed seconds divided by the AC count, so per-AC latency regressions are visible even when AC counts vary between runs.
- A count of 0 is emitted as `ac_count=0` with no avg field (no division by zero); a missing count (non-Phase-2 contexts) keeps the legacy format byte-for-byte.
- Debug-log JSONL entries are unaffected — the extension is timing-line only.

**Evidence-scope cap (Phase 2, LP-0MSQ32WM5000NCB7):** the parent/child/batch deep prompts instruct the model to cite **at most N file:line references per criterion, minimum 1** (prompt-level only; parsed evidence/verdicts are never mutated, so verdict semantics and the canonical report format are unchanged). This bounds evidence-JSON generation — the dominant Phase 2 cost (Phase 2 is 66% of audit model time on inputs of only ~0.5–2.5K tokens) — without changing the model. Resolution precedence (config contract):

1. `--max-citations-per-ac N` CLI flag (issue and project subcommands; highest)
2. hardcoded default `_DEFAULT_MAX_CITATIONS_PER_AC` = 5

Invalid values (0, negative, non-int) fail closed to the default with a warning (mirrors `_resolve_max_child_audits`). **Trade-off:** a smaller cap shortens deep analysis but narrows evidence breadth; the ≥1 file:line floor keeps every verdict substantiated. The benchmark `skill/audit/tests/test_audit_runner_phase2_benchmark.py` (`@pytest.mark.benchmark`, opt-in via `AUDIT_RUN_BENCHMARKS=1`) measures the median `phase2_deep` latency reduction against the 2026-08-12 baseline (median 1324 s of 1537/1324/903; threshold 927 s = 0.70×).

**File-scope manifest (Phase 2):** Each Phase 2 prompt (parent `phase2_deep` and every child `phase2_child:<i>`) now includes a **FILE SCOPE** section built from the work item's **Key Files** section, the **git changed-file list** (`git diff --name-only HEAD` + `git status --porcelain`), the **item's committed touched files** (resolved via `_resolve_touched_files` — files in commits referencing the item id plus Key Files, SA-0MUJNZ5RN0078B5M), **Phase 1 evidence file:line references** (so the model verifies named files rather than re-discovering them), and a lightweight **repository index** (top-level layout with file counts). The committed-touched-files source is what keeps a fully-committed item on a clean checkout in scope: the working-tree diff is empty there, so without it the manifest omits the item's real changes and Phase 2 returns false "outside the manifest" verdicts. Paths are de-duplicated across the three file sections (each file is named once) and the combined listing is bounded by `_FILE_SCOPE_MAX_FILES`. The prompt instructs the model to read ONLY in-scope files and to avoid unbounded `find`/`grep -r`/`ls -R` exploration. This bounds the dominant Phase 2 cost (unbounded repo exploration) without changing verdict semantics. If git is unavailable, the manifest degrades gracefully to the Key Files/evidence/index entries that can still be determined. See `docs/dev/audit-phase2-performance-evaluation.md` (SA-0MSAHR63100415PM) for the underlying evaluation.

**Low-risk/small-item skip (Phase 2, SA-0MSQ026T3009QY2L):** When a work item has `effort` ∈ {Extra Small, Small} **and** `risk` = Low (the first-class fields populated by the effort-and-risk skill), Phase 2 deep code analysis is skipped — Phase 1 verdicts stand unchanged (`met` remains `met`) and the AC evidence notes the skip reason (e.g. `Phase 2 deep analysis skipped (effort=Small, risk=Low): small, low-risk item per SA-0MSQ026T3009QY2L. Phase 1 verdict stands.`). The runner prints a diagnostic when the skip applies (e.g. `Skipping Phase 2 deep analysis: effort=Small, risk=Low. Phase 1 verdicts stand unchanged.`) and the report summary records the skip via `phase2_skip_note` instead of claiming deep analysis completed. Key semantics:

- **Tree-wide, per-node:** the parent and every child in the cascade are evaluated independently against the criterion (`_is_low_risk_small(effort, risk)`). A qualifying child is dropped from the Phase 2 `pending` list in `_run_phase2_deep_analysis` (both the batch and per-child paths) with its Phase 1 `ac_results` left intact; a non-qualifying child still gets deep analysis. In the child-first (`--audit-children`) flow a qualifying parent skips its own deep call and passes children through with `skip_parent_deep=True`.
- **Fail-closed:** missing/empty/unknown `effort` or `risk` ⇒ Phase 2 runs as usual — the skip never applies on absent data.
- **Unconditional:** no override flag or env var forces deep analysis for a qualifying node (AC 4); the narrow exception is the *only* case where a passed Phase 1 gate does not proceed to Phase 2.

**Child verdict reuse (Phase 2):** When a child's own fresh audit already produced a ready verdict (`child_audit_ready=True`), the parent Phase 2 **skips** the duplicated child deep-analysis call (`phase2_child:<i>`) and reuses the child's existing `ac_results`. The same skip applies to children whose own fresh audit returned an explicit **'not ready to close'** verdict (`child_audit_not_ready=True`, P12): their own pipeline already ran deep analysis on the same ACs, so the parent Phase 2 reuses the child's own persisted audit findings (parsed from the child's audit report AC table, falling back to the Phase 1 screening results when the table cannot be parsed). Children with no fresh audit verdict (stale / no audit) still get parent deep analysis. Freshness is decided by `_get_child_audit_verdict`: the content-fingerprint gate is the PRIMARY test (stored content fingerprint vs the child's current item data — unchanged + verdict present = fresh), with the legacy time gate as the floor for fingerprint-less reports (LP-0MSQ32MF200675AR); `--force` bypasses both. Because the reuse decision is made in the Phase 1 pre-pass (see below), a reused child costs ZERO pi calls across the whole run — no Phase 1 screening and no Phase 2 deep/batch entry — while a 'not ready' child still blocks the parent's Ready-to-close evaluation.

**Phase 1 batch screening and model routing (SA-0MVI6VRJT005M650):** Phase 1 is the dominant measured cost centre (44 % of call time on the committed baseline, 62 % on the epic brief's accounting), and it runs as one parent screen plus N child screens — the N of the N+1 structure. Two opt-in levers reduce it without touching verdict semantics:

- **`--batch-phase1` / `AUDIT_PHASE1_BATCH`** (default **off**) folds every pending child's AC screen into **one** indexed `pi` call (context `phase1_batch`). The prompt enumerates each child with a `child` index and its criteria with per-child `index`es (each child's FILE SCOPE manifest is included), and asks for a single flat array of `{child, index, verdict, evidence}`. A child whose entries are missing from the reply — or a reply that is not parseable at all — degrades to the conservative `partial` for those criteria, exactly as a failed single-child screen does, so batching can never turn an unexamined AC into `met`. The in-main-slot mode is inherently sequential and is never batched. Off by default so no existing invocation changes behaviour until the parity evidence is reviewed.
- **`--phase1-model` / `AUDIT_PHASE1_MODEL`** (default: unset ⇒ the resolved audit model) selects a faster model for Phase 1 screening only; Phase 2 deep analysis keeps the full model. Unset by default so no invocation silently changes model. A fast Phase 1 model that cannot produce a parseable verdict array is retried once on the full model before degrading to `partial` (the pre-existing AC4 safe fallback, now also applied to the batched path).

**Recorded parity (frozen semantics):** a fixed 4-child × 2-AC item set with a scripted model answer produces byte-identical `verdict`/`evidence`/`text` per criterion on both paths, while the per-child path makes 4 calls and the batched path makes 1. This is asserted by `test_phase1_batch_parity_with_per_child_on_fixed_item_set`, together with call-count reduction (`test_phase1_batch_issues_fewer_calls_than_n_plus_one`: a 10-child parent issues 1 batched call versus 10 in N+1), missing-child degradation to `partial`, and unparseable-response degradation. The `met`/`unmet`/`partial`/`adjusted` vocabulary and the ready-to-close gate are unchanged.

**Parallel child deep analysis (Phase 2):** Independent child deep-analysis calls (`phase2_child:<i>`) run concurrently with a slot-aware dynamic ceiling (LP-0MSQ32S2M001EA74): the runner queries the local proxy status endpoint (`/llama/local/status` → `available_slots`/`total_slots`; `AUDIT_SLOT_STATUS_URL` overrides verbatim, otherwise the endpoint is derived from `AUDIT_PROXY_BASE_URL` (default `http://192.168.0.199:8000`) plus `/llama/local/status` so it shares the proxy host; short 1s timeout, fail-open) once per child-call batch dispatch and caps the ceiling at `min(free-slots, configured_max)` with a floor of 1. When the slot query fails, the runner degrades gracefully to the configured static ceiling — `AUDIT_MAX_CHILD_CONCURRENCY` env var (integer ≥1) or the `AUDIT_PARALLELISM` env var (default 2, set to `1` for strictly-sequential historical behaviour); the static knob remains the floor/fallback. The parent deep-analysis call always runs first and is never parallelised. Child workers are exception-isolated: a failure or timeout in one child degrades that child to `partial` (or falls back to its existing ACs) without affecting the others; on persistent executor failure the runner falls back to sequential execution. This collapses Phase 2 wall-clock from N sequential calls to ~N/cap while preserving per-child verdict isolation and avoiding slot contention with sibling sessions.

**Child audits in the main LLM slot (SA-0MT2XRGEU0009QRE):** a config gate selects between two child-audit execution modes: env var `AUDIT_CHILD_IN_MAIN_SLOT` and CLI flag `--child-in-main-slot` (flag wins), **default `true` (in-main-slot mode)**; `--no-child-in-main-slot` / env `false` selects the separate-process path below, which remains fully retained.

- **In-main-slot mode (default):** child Phase-1 AC-review screens (`_phase1_review_child_acs`) and Phase-2 child deep analysis (`_deep_analyze_child`) run in the main LLM slot — **no new `pi` subprocess session is spawned per child**. The runner emits a structured `[AUDIT_IN_MAIN_SLOT_WORK]` work item (the exact screen/deep prompt the invoking agent session should run inline, with the phase label and child id) followed by a `[AUDIT_IN_MAIN_SLOT_COMPACT] /compact` instruction **after each child audit before continuing** — the session compacts so context stays within budget while auditing many children. Child verdicts are left pending (`partial`, evidence "main-session review") until the main session performs the child audit and persists it; re-running the parent audit then reuses the fresh child audit with zero pi calls (child-verdict reuse, Feature 1/LP-0MSQ32MF200675AR). Children are processed sequentially (one main slot) and Phase-2 batch mode (`--batch-phase2`) is not applicable in this mode (batch would still spawn one pi session).
- **Separate-process mode (gate `false`):** the unchanged historical path — a `pi` subprocess session per child for Phase-1 screens and Phase-2 deep analysis with the slot-aware concurrency ceiling and parallel child deep analysis described here. Restore it with `AUDIT_CHILD_IN_MAIN_SLOT=false` or `--no-child-in-main-slot` (documented fallback when the main-slot mode misbehaves).

**Child-audit execution contract (SA-0MU32TE120012T49):** in-main-slot mode never presents a pending child as a normal result. Whenever any child AC is still pending main-slot review, the assembled report emits `Child screens pending: N (main-slot) — <child ids>` immediately after the `Ready to close:` header, the summary gains a `Child-audit execution gate:` line naming the children and the remediation, and closure is forced to `Ready to close: No` (the JSON payload exposes `pending_child_screens` and `ready_to_close: false`). A resumable signal (`<issue_id>.pending-screens.json` in the checkpoint directory, default `.worklog/audit-checkpoints/`) records the outstanding child ids and is deleted automatically when none remain, so a subsequent run completes exactly those child screens via child-verdict reuse without re-running completed phases. Detection keys on the in-main-slot `partial` evidence (`_pending_main_slot_child_ids`); a pending screen can never be silently mistaken for a reviewed child.

**Resume-cycle composition (SA-0MVSTZ71J001P67S):** the documented resume instruction — perform each emitted `[AUDIT_IN_MAIN_SLOT_WORK]` screen, persist the child audit, re-run the parent — is now reachable end to end, in both service cases:

**Persist command (SA-0MWWE4XQ8005WM3C).** The exact command a session must run to persist a serviced screen is `wl audit-set <child> --ready-to-close <yes|no> --audit-file <path-to-report>`; the emitted `[AUDIT_IN_MAIN_SLOT_WORK]` payload carries it as `persist_command`, and the pending-screens signal instructions name it. A report written by `wl audit-set` carries **no** `Audit content fingerprint (v…)` line in its text, but `wl` stores the child's schema-2 content digest in the audit **record** (`audit-show --json` → `audit.fingerprint`). `_resolve_stored_content_fingerprint` reads that record digest as an **additive fallback** to the embedded line, so the reuse gates (`_get_child_audit_verdict` and `_get_child_content_fresh_verdict`) accept and collect a session-persisted verdict with zero child `pi` calls — and the persist-overwrite guard skips a pending placeholder over it. The embedded line stays authoritative for runner-persisted reports (the strict v2/v3 content gate is unchanged), `--force` still re-audits every child, and a report with neither source remains fingerprint-less (legacy time-gate floor). Persisting **after** any comments/status changes on the child is still recommended for older `wl` builds, but no longer required for convergence.

- **Same session (D1 + Phase 1 reuse).** The invoking session services the screens immediately after the first run and re-runs the parent. The first run succeeded, so its phase checkpoint was cleared; the re-run is not short-circuited by the content-fresh stored report because the pending-screens signal suppresses the freshness gate (see *Pending-screens exception* above), and the ordinary Phase 1 child-verdict pre-pass collects each serviced child (`reused_from`, `child_audit_ready`, **zero** child `pi` calls).
- **Later session (D2 — checkpoint-resume re-resolution).** A previous session may die after completing the child orchestration (crash, in-process stall abort, bash-tool timeout), leaving a `phase1_children` (or `phase2`) checkpoint whose restored `child_results` still carry `MAIN_SLOT_PENDING_EVIDENCE`. Treating that phase as complete would replay the placeholders, re-derive the same pending list and rewrite the signal forever. `_run_phase_children` therefore calls `_re_resolve_pending_main_slot_children` after restoring the checkpoint state: a restored child carrying the pending marker is **not** resolved and is re-run through the same child-verdict reuse path (`_get_child_audit_verdict` → `_child_acs_from_own_audit`), so its freshly persisted audit is collected with zero `pi` calls. The refreshed `child_results` are written back with `mark_completed(PHASE_CHILDREN, …)` **before** Phase 2, so a later resume sees resolved children instead of replaying the placeholders again. Conservative by construction: a child with no stored audit, a stale stored audit (changed title/description) or under `--force` is left exactly as restored and stays pending, so the resume never fabricates a serviced state and `Ready to close: Yes` remains impossible while a genuine screen is outstanding.

In both cases the composed outcome is identical: no `Child screens pending` gate, `pending_child_screens: []` in the JSON payload, the signal file removed and zero child-screening `pi` calls. Composed regression coverage lives in `skill/audit/tests/test_audit_runner_child_in_main_slot.py` (`TestResumeCycleEndToEnd`, both service cases) alongside the D1 gate tests in `test_audit_runner_freshness.py` and the checkpoint-resume tests in `TestCheckpointResumeReResolvesPendingChildren`.

**Test checkpoint-directory isolation (SA-0MXNZPO80001HCWJ):** the end-to-end tests in `test_audit_runner_child_in_main_slot.py` isolate the checkpoint directory module-wide — an autouse fixture (`_isolate_checkpoint_dir`) points `AUDIT_CHECKPOINT_DIR` at the per-test pytest `tmp_path`; an explicit `--checkpoint-dir` still takes precedence — because the pending-screens signal and the unserviced-child stale-signal read resolve through the same directory. A signal leaked from a previous run into `<repo>/.worklog/audit-checkpoints` makes the next run classify the freshly emitted screens as unserviced and silently drops the `Child screens pending` gate; the module's `TestCheckpointDirIsolation` guard pins the hermetic contract.

**Unserviced in-main-slot assessment (SA-0MVAWFUU0004VW45 / SA-0MVAWFYZE0040SQ3):** a child whose `[AUDIT_IN_MAIN_SLOT_WORK]` screens were emitted by a **previous** run and never serviced must not re-block the parent's readiness decision when the parent is re-audited. Detection is two-fold (`_is_unserviced_main_slot_child`): the child id appears in the *stale* pending-screens signal — the `<issue_id>.pending-screens.json` written by the PREVIOUS run, read via `_read_pending_screens_signal` (best-effort: missing/unreadable file ⇒ empty set) — AND its `ac_results` still carry the unserviced in-main-slot pending marker (`partial` verdict + `main-session review` evidence, `MAIN_SLOT_PENDING_EVIDENCE`). Screens freshly emitted in the CURRENT run never match (they are not yet in a stale signal) and keep the execution-contract behaviour above. For each unserviced child the parent applies, in both the markdown report and the JSON payload:

- **Stored-verdict inheritance:** when a previously STORED child verdict exists — the `reused_from` / `child_audit_ready` markers recorded by the child-verdict reuse path (LP-0MSQ32MF200675AR) — the parent INHERITS it: the child's stale `partial` ACs are excluded from `all_ac_acceptable` (`_child_has_stored_verdict`), the child is subtracted from the pending gate, and the parent may report `Ready to close: Yes`.
- **Not-assessed marking:** with NO stored verdict the child is reported **not-assessed**: it is subtracted from the pending gate (so it does *not* trigger `Child screens pending`), but its `partial` ACs still count against `all_ac_acceptable`, so the parent is never reported ready for that child (`Ready to close: No`).
- **Reason codes (machine-parseable diagnostics, AC3):** each affected child is classified by `_classify_child_assessment_reason` into `unserviced_in_main_slot` (stale pending marker present, regardless of stored-verdict availability) or `not_assessed` (genuinely not-ready child — `child_audit_ready` is `False` — with no unserviced marker). The markdown report emits a greppable `Child assessment reasons: [<reason>] <id>, …` line; the JSON payload exposes `child_reasons` (`{child_id: reason}`) and `not_assessed_children` (`[{id, reason}]`). Assessed children (stored-verdict-inherited, `in_review`/`done`, exempt) get no diagnostic.
- **Interactive runs unchanged (SA-0MVAWFQ4A002XCAO AC4):** none of the above suppresses the full in-main-slot workflow. A child whose screens the invoking session DID service carries a fresh stored verdict with no pending marker and is classified assessed (no diagnostic; ready path and reuse markers unchanged). The stale-signal subtraction never applies to an interactive run's own freshly emitted screens — those still force `Ready to close: No` via the execution contract.

**Proxy cheap-mode serialisation (startup):** At runner start (`main()`, before any pi call) the runner queries the llm-manager proxy mode endpoint — `GET <base>/admin/mode` (`AUDIT_PROXY_BASE_URL`, default `http://192.168.0.199:8000`; ~3 s timeout, fail-open) — and parses the JSON `mode` field. When the mode is exactly `cheap` (e.g. during the default 01:00–10:00 local cheap window), the runner serialises this run's pi calls by setting **both** `AUDIT_PARALLELISM=1` **and** `AUDIT_MAX_CONCURRENCY=1` in its own process environment **only when it has no explicit request and no free second slot** (SA-0MUZEIAD0008LUFN): an explicit `AUDIT_PARALLELISM` / `AUDIT_PHASE2_PARALLELISM` request is authoritative and is never overwritten, and otherwise the runner consults the live slot status (`/llama/local/status`) and keeps the run parallel when >= 2 slots are free (the cheap pool is `session_slot_pool_size: 3`). It prints a detection line to stderr. The change is per-process (`os.environ`) — it affects only this run's spawned pi subprocesses, never other processes or audits; `AUDIT_MAX_CONCURRENCY=1` is defensive against sibling dispatchers sharing the same host-wide flock ceiling. Any other mode (including `fast`) or a failed mode query leaves all parallelism settings unchanged (fail-open) and logs a warning to stderr only on query failure; a failed slot-status query likewise leaves the configured static ceiling unchanged. Verdict semantics and the two-phase pipeline are unaffected. Mode *switching* (`POST /admin/set-mode`) is out of scope — the runner is read-only (SA-0MSN04X2S006ONH0).

**Retry tuning (Phase 2):** Long agent-mode Phase 2 calls (`phase2_deep` / `phase2_child`) retry provider errors at most once (`_PHASE2_MAX_RETRIES = 1`), instead of the `_PI_MAX_RETRIES`=2 budget used by short Phase 1 bare calls. A provider error late in a long agent-mode call no longer restarts it multiple times (worst case was ~3 x 1800s before this change); the call degrades to `partial` with the existing provider-error diagnostic after the bounded retry.

**Batch deep analysis (Phase 2, P6):** When enabled via the `--batch-phase2` flag or the `AUDIT_PHASE2_BATCH` env var (truthy `1`/`true`/`yes`/`on`; CLI flag wins, default OFF), Phase 2 folds the parent's acceptance criteria and each pending child's criteria into ONE indexed `phase2_batch` pi call, then routes the indexed verdicts back to the parent and per-child AC lists. This replaces the N+1 `phase2_deep` + `phase2_child:<i>` sequence with a single call for audit runs that have pending children. The batch call uses the same file-scope manifest, read-only tools, and verdict semantics as the per-call path. If the batch call fails (provider error, timeout, or unparseable output), the runner **falls back** to the existing per-call deep-analysis path, so batching can never make an audit worse than the default behaviour. Batching only applies when there are pending (not-ready) children; children with fresh ready audits are reused as in the standard path.

**Tools-enabled invocation (Phase 1 and Phase 2):** Phase 1 (parent AC screening + child AC screening) and Phase 2 deep analysis call Pi with
`enable_tools=True`, which appends
`--tools read,bash,grep,find,ls --exclude-tools ask_question` to the pi command.
This gives the model file-reading capabilities to verify ACs against
implementation code. Only the project-level audit summary call remains in bare
LLM pipe mode (`enable_tools=False`).

**Bounded scanning (Phase 2):** The Phase 2 prompts include a **SCANNING** block
that directs agents to the bounded helper `./scripts/scan.py` and the native
wl CLI instead of improvised recursive greps:

- Worklog lookups: native wl CLI only — `wl list <term> --json` for
  case-insensitive substring matching over id/title/description, and
  `wl show <id> --json` for exact/unique-ID resolution (tolerant: exact-first,
  unique substring fallback). Never greps the `.worklog/` tree.
- Code search: `python3 ./scripts/scan.py search-code <pattern> --path <dir> --type py`
  (bounded rg with prunes for node_modules/.git/.worklog/.audit_debug and
  `audit_debug_*.jsonl`, max file size, explicit path).
- File listing: `python3 ./scripts/scan.py list-files --path <dir> --type py`
  (maxdepth 2, same prunes).

Unbounded recursive greps over the repo root or `.worklog/` (e.g.
`grep -r ... .` or `grep -r ... .worklog/`) are forbidden. Worklog lookups use
the native wl CLI: `wl list <term> --json` for substring matching,
`wl show <id> --json` for exact/unique-ID resolution. The interim scan.py
worklog-lookup wrapper was retired by SA-0MSOMINF8007K9S4 once the wl
CLI gained tolerant ID resolution; note that `wl search <keywords> --json` is
full-text search (FTS, token/prefix based) — **not** a substring matcher — and
must not be presented as one.
See `docs/dev/audit-grep-scan-patterns.md` (SA-0MSBR06GX0051T1Q) for the
pattern catalogue and benchmark.

**Debug logs are transient (Phase 2):** Debug files (`audit_debug_*.jsonl`)
are written for every call that returns plus explicit `--debug-log`, live
under `~/.audit_debug/<project>/` (outside `.worklog/` and the repo tree, so
scans never walk them), and are swept by
`./scripts/cleanup_debug_logs.py` (dry-run default, `--apply`,
`--older-than N` days, default 14). Successful audit runs delete their own
debug file; failed runs keep full-content forensics. Never read them back
programmatically — use `wl show <id> --json` / `wl list <term> --json` instead.

**Reason taxonomy (SA-0MU32TAMB007HI99):** each debug entry carries a `reason`
and an explicit `parse_ok` field, so a returned call can never be mistaken for
a parse failure:

- `reason: call_trace` — the call returned; `parse_ok` is `true` when a JSON
  array was expected and found, `false` when it was expected and not found,
  and `null` when the caller did not declare a JSON expectation.
- `reason: parse_failure` — a genuine parse failure: the caller passed
  `json_expected=True` and the production extractor found no JSON array
  (`parse_ok: false`).
- `reason: provider_error` — a provider/transport failure
  (`parse_ok: null`); never conflated with a parse failure.
- `reason: debug_log` — an explicit `--debug-log` path was supplied.

Only call sites that pass `json_expected=True` (the Phase 1 parent/child AC
screens, Phase 2 parent/child deep analysis, the batch path, the
false-positive screen, and the verdict re-ask) can ever record
`parse_failure`. Consumers MUST key off `parse_ok`/`reason`, not the mere
presence of a debug entry.

**Per-run reliability summary (SA-0MU32TH89000YHP9):** every `audit_runner.py
issue` run emits **exactly one** machine-greppable summary line to stderr and
appends it to the persisted report:

```
AUDIT_RELIABILITY_SUMMARY calls=<n> parse_ok=<n> parse_failed=<n> timeouts=<n> child_skips=<n> provider_errors=<n> concurrency_waits=<n> verdict_reasks=<n> child_screen_timeouts=<n> parent_screen_timeouts=<n> elapsed_seconds=<x> run_id=<hex> started_at=<epoch>
```

The keys (and their order) are the stable contract `RELIABILITY_SUMMARY_KEYS`;
do not rename or reorder without a version bump (new keys are appended). Counts
are accumulated across
all Pi calls in the run, including re-asks: `calls` (Pi calls),
`parse_ok`/`parse_failed` (JSON-array extraction outcomes where a JSON array
was expected), `timeouts` (`_timeout` results), `child_skips` (children
recorded `partial (budget exceeded)`), `provider_errors` (`_provider_error`
results), `concurrency_waits` (audit-slot `_concurrency_timeout` results),
`verdict_reasks` (bounded JSON-contract re-asks issued —
SA-0MVI6VNDF001VE1S), `child_screen_timeouts` (child Phase-1 screens
that hit their budget and were quarantined as `partial` —
SA-0MVI3608M0080QLW), and `parent_screen_timeouts` (parent Phase-1 screens
that hit their right-sized budget and were quarantined as `partial` —
SA-0MVJ3Q662006RDJR). A **per-attempt identity** (SA-0MW0LROWQ000JVTM AC3) is appended AFTER the stable key set plus `elapsed_seconds`: `run_id=<hex>` (a fresh UUID4 hex regenerated by `_rel_reset()` at the top of every `cmd_issue` run) and `started_at=<epoch>` (the wall-clock start timestamp, seconds with millisecond precision). Because both are regenerated per attempt, an operator can always tell whether the numbers they are reading came from the attempt they just ran — a stale stored report (e.g. a previous run's summary kept because its report was never re-persisted) can never be mistaken for the current attempt, and existing dashboards keep their column positions (the two identity keys are appended, never interleaved). The line is emitted once per run via
`emit_reliability_summary()` — from the
normal report path and, where possible, from an early-exit `finally` (timeout
or abort before report assembly) so partial runs are still measurable. It
contains counts only — never prompts, secrets, or credentials.

**Phase 1 performance treatment (P7):** Phase 1 (automated screening) now
mirrors the Phase 2 performance pattern, which removed the dominant Phase 1
wall-clock cost (unbounded repository exploration during AC screening):

- **File-scope manifest + SCANNING block (Phase 1 prompts):** Both the parent
  AC screening prompt (`context=parent`) and every Phase 1 child AC screening
  prompt (`context=child:<id>`) now include a **FILE SCOPE** manifest (Key
  Files + git changed-file list + repository index) and the same **SCANNING**
  block used by Phase 2, so the model verifies in-scope files with the bounded
  `scan.py` helpers instead of unbounded `find`/`grep -r`/`ls -R` exploration.
  Phase 1 prompts keep the same verdict guidance (met/unmet/partial/adjusted
  with the same normalisation) — only the reading strategy changed.
- **Child verdict reuse (Phase 1, LP-0MSQ32MF200675AR):** The child persisted-audit verdict is computed **before** the Phase 1 child AC review loop, using the same item-data-only content-fingerprint freshness gate as the item-level gate (stored content fingerprint unchanged + verdict present = fresh; legacy time gate only for fingerprint-less reports). A child with a fresh valid audit — ready OR explicit not-ready verdict — **skips the Phase 1 child AC screening call entirely** (zero pi calls) and reuses the AC verdicts persisted in its own audit report (parsed from the report's AC table; if the table cannot be parsed, each extracted AC falls back to `met` with a reuse note, since a fresh ready audit deems all ACs acceptable). The child result records `reused_from=<auditedAt>` and the parent report marks it (`Child verdict reused from <auditedAt> — content unchanged, no fresh audit performed.`). `--force` bypasses reuse (all children re-audited); reused children are NOT re-persisted by the parent (their own audit is authoritative) and child reports the parent does persist embed the content fingerprint. Completed/done children remain exempt (AC5). The auto-trigger loop reuses these pre-computed verdicts instead of re-querying `wl audit-show` per child.
- **Parallel Phase 1 child screening:** Pending (no-audit / not-ready)
  children are reviewed concurrently with the same slot-aware dynamic
  ceiling used by Phase 2 (`_resolve_child_concurrency()` — see
  "Parallel child deep analysis (Phase 2)" below; queries
  `/llama/local/status` for free slots, fail-open to
  `AUDIT_MAX_CHILD_CONCURRENCY` > `AUDIT_PARALLELISM` > 2; set to
  `1` for strictly-sequential behaviour; proxy cheap-mode startup
  detection forces both to 1 — see "Proxy cheap-mode serialisation
  (startup)" below). A single pending child or
  parallelism=1 falls back to the sequential path. Workers are
  exception-isolated exactly like Phase 2: a Pi failure degrades that
  child to diagnostic `partial` verdicts without affecting the others,
  and the elapsed-time guard still skips remaining children near the
  parent timeout.

See `docs/dev/audit-phase1-performance-evaluation.md`
(SA-0MSF3RXU8005CFGD) for the measured Phase 1 wall-clock reduction.

### Code Quality Integration

Runner performs code quality checks before AC verification (invokes `../code_review/scripts/code_quality.py`):

1. Language detection → linter probing (ruff, eslint, markdownlint, shellcheck) → findings classified by severity
2. **Scoped to the work item's files** (SA-0MSKB6VWU000RT58, SA-0MUI5ZYO6002W3KD): the scan lints only the resolved file scope instead of the whole repo, bounding the dominant full-repo lint cost. Scope resolution (single helper, `_resolve_code_quality_scope`) is: the **git changed-file list** (`git diff --name-only HEAD` + `git status --porcelain`); when that list is empty — the normal post-merge state, where the item's work is already committed to `dev` and the checkout is clean — the item's **committed touched files** (files in commits referencing the item id, commit shas recorded in its comments, plus its **Key Files**, resolved via `_resolve_touched_files`). An **empty effective scope lints nothing**: the scan is skipped and the reason surfaces through `code_quality_skipped_reason` (rendered as `Code quality check skipped: …`). The scan is never widened to the whole repository — `_run_ruff_check` treats a falsy `files` argument as a whole-project scan, so neither `None` nor `[]` may be passed. Both code-quality call sites (the Phase 1 scan and the remediation re-scan) resolve scope through this one helper, so an unrelated pre-existing critical finding in the same repo can never be reported against the item under audit. **Bounded to the audited project** (SA-0MVPDTSRV0049KW2): both scope sources pass through `_filter_code_quality_scope`, which drops any resolved path that lies **outside the project root** (symlink/`..`-safe: paths are `Path.resolve()`d first) or **inside a nested git repository** (an ancestor between the file and the root carries a `.git` entry — a submodule gitlink or a nested checkout). Without this bound, a work item's `Key Files` or a commit touching a submodule could drag submodule or foreign-repo files into the lint, and `create_quality_epics` would then file *critical* items against code the audited project does not own — blocking the owning project's next release at the ship skill's critical-items gate (observed 2026-10-26 during the ContentCreator v0.1.8 release). A scope that filters down to nothing degrades to the same empty-scope skip (never a whole-repo fallback); in-scope paths keep their original form and order.
3. **Read-only (never auto-fixes)**: audits call with `fix=False` — linters may not mutate files during an audit. Findings that were previously auto-fixed now surface as findings (severity classification unchanged).
4. Critical/high findings → "Ready to close: No"; medium/low are warnings
5. Quality epics ("Quality Improvement - Refactoring") created/reused for findings
6. If `code_quality` module unavailable, continues with warning
7. **Non-Python changed files never reach ruff** (SA-0MSTMAPL40019JX5): the
   scoped file list is narrowed to Python extensions (`.py`, `.pyi`, `.ipynb`)
   before ruff is invoked, because ruff parses every explicitly passed path as
   Python and ignores `exclude` for explicit arguments — a YAML changed file
   once produced 121 false-positive `invalid-syntax` findings that were
   auto-created as work items. When nothing lintable changed, ruff is not
   invoked at all (no whole-project fallback for a scoped run, including
   `--fix` mode). As defence in depth, the epic creator drops any
   Python-only-linter finding on a non-Python file, so such a finding can
   never become a work item.
8. **Identity-based filing is idempotent** (SA-0MX61QKFQ0063C93): a
   code-quality finding's identity is `(rule, repository-relative path)` —
   the line number is excluded from the identity and from the child title.
   `create_quality_epics` carries it in a `Refactor-Finding-Key:` marker
   (immediately below the description heading), so the same identity is
   recognised across line drift and worktree prefixes. Findings are
   re-validated against the current tree before filing (a ruff rule is
   re-run with `ruff check --isolated --select <RULE>` and a missing target
   file is definitive; indeterminate cases fail open), and filing is skipped
   when a non-deleted item already covers the identity in any status —
   open **or** completed — unless the finding explicitly reports a
   regression (`regression: true` or an identity in `regressions`), which
   files a fresh item recording the completed item it re-opens. Several
   instances of one identity in a scan produce one item. Both
   `create_quality_epics.py` paths share this one implementation (the
   hyphenated `skill/code-review/scripts/` path is a re-export shim).
9. **Cwd-independent linter invocation** (WL-0MWVZEZXC00748QD,
   WL-0MWVZF57Y005VOKN): every linter call site funnels through
   `_invoke_pinned(runner, cmd, root)` in `linter_runner.py`, which invokes the
   child process with `cwd=<project_root>` (ruff check and `--fix`/rescan,
   eslint, markdownlint, shellcheck and dotnet-format; both shipped copies of
   the module). The audit validates its file scope against `project_root` (the
   audit's code root) but may itself run from a **different repository**. With
   the inherited cwd, ruff resolved relative path arguments — and its config
   discovery — against the caller's directory, so files that exist under
   `project_root` were reported as ghost `E902 No such file or directory`
   findings (evidence: WL-0MWTZEDWG008YMGQ, 2026-11-25T05:49:58Z, three false
   HIGH `E902` findings on ContextHub paths while the audit code root was
   SorraAgents). Pinning the child cwd makes a scan result independent of where
   the caller stands. A genuinely absent path still reports `E902`, so real
   findings are never suppressed; a cmd-only runner double keeps working via a
   retry without the `cwd` keyword.

   **Invariant (SA-0MX58U57X007SO0Q):** the linter subprocess cwd must always
   be the resolved per-audit code root (`--code-root` when supplied, else the
   owning project root), and **every runner wrapper on the audit path must
   preserve a `cwd` keyword** and forward it to the base runner
   (`_cwd_aware_runner`'s wrapper and `_default_runner` both accept and forward
   `**kwargs`, including `cwd`). Before the wrapper forwarded `cwd`, the
   `TypeError` retry above silently dropped the pin on every cross-repo audit,
   so ruff resolved the code-root-relative file list against the launch
   checkout and filed one phantom high `E902` per scoped file — the audit then
   reported `Ready to close: No`, skipped Phase 2 and created spurious high
   work items in the launch repo's worklog. Keep the `cwd` keyword when adding
   or changing a runner wrapper; the seam is pinned by
   `tests/test_linter_runner_cwd.py`.

9. **Deterministic ruff rule selection** (SA-0MY3W8HZT006U9QQ): ruff's
   built-in default rule set is not stable across versions — ruff 0.16.0
   enables 413 rules (including stylistic `I001`/`ISC004`/`B023`), far beyond
   the long-standing `E4/E7/E9/F` baseline — and a repo with no committed ruff
   config inherits it. Every unfiltered scan therefore churned a stream of
   low-value false-positive producer-decision chores.
   `_run_ruff_check` and the fix-mode builders (both shipped `linter_runner`
   copies) now append `--select E4,E7,E9,F` when the project has no explicit
   rule selection (`select` / `extend-select` in `ruff.toml`,
   `.ruff.toml`, `pyproject.toml` `[tool.ruff]`, or `setup.cfg` `[ruff]`); an
   explicit project selection is never overridden, and a
   `per-file-ignores`-only config (from the remediation loop) still receives
   the fallback. This repository commits a root `ruff.toml` with that curated
   selection and `[lint.isort] known-first-party`, so the non-isolated scan
   reads it directly. `ruff.toml` also carries a test-scoped
   `[lint.per-file-ignores]` E402 exemption (`skill/*/tests/*.py`,
   `tests/*.py`) — the producer-approved relaxation for the test `sys.path`
   bootstrap (`SA-0MY4F94HH008NMZI`, Option A), deliberately narrower than the
   SA-0MY3W8HZT006U9QQ "no sweeping rule ignores" constraint so production
   E402 findings stay visible. The generated `Audit-Verification-Command` keeps
   `--isolated` (used by `reverify` to reproduce a diagnostic independent of
   config) — only the non-isolated scan changes here.

- Persist from stdin: `cat report.md | python3 ./scripts/persist_audit.py --issue-id SA-123`
- Persist from a file: `python3 ./scripts/persist_audit.py --issue-id SA-123 --file report.md`
- Persist from a CLI string: `python3 ./scripts/persist_audit.py --issue-id SA-123 --report "Ready to close: Yes\n..."`
- The persister is cwd-independent: without `--worklog-dir`, the store is
  auto-resolved from the work-item id prefix (prefix-to-sibling scan) with a
  cwd-chain fallback, so `persist_audit.py` can be launched from any directory
  (e.g. the skill install dir) and still persist to the item's own store
  (SA-0MSKQERKH002IBLG). An explicit `--worklog-dir` keeps highest precedence.
  The repo-scope facet of the skill-dir launch pattern is now cwd-independent
  too: the code-quality scan, remediation loop, `_repo_index` fallback,
  debug-log directory, and F3 suite-execution cwd all read the **per-audit
  target root** resolved from the worklog owner (SA-0MSRLECW2001AA15).

**Unique report file naming convention:**

- When persisting an audit report from a *file* (or writing a report to disk for later
  persistence), the file MUST use a unique name per work item:
  `audit_report_<work-item-id>.md` (e.g. `audit_report_OSL-0MSABC7SB001NVUN.md`).
- Never use a fixed/shared path such as `/tmp/audit_report.md` — a stale report left over
  from a previous audit of a *different* work item can be read back and persisted to the
  wrong item (cross-work-item contamination).
- This convention applies to any file-based persistence flow: the runner, manual agent
  workflows, and `persist_audit.py --file`.

**Identity guard (mandatory):**

- `persist_audit.py` rejects a report that clearly references a *different* work item than
  the target `--issue-id` (it names one or more work-item IDs but not the target). The
  rejection prints a clear error to stderr and exits non-zero — the report is NOT persisted.
- A report that mentions the target ID is always accepted, even when it also references
  other IDs (e.g. parent reports that include child-audit sections).
- A report that mentions *no* work-item ID is accepted with a warning (conservative: absence
  of any ID does not "clearly reference a different work item", so it must not block
  persistence).

Notes:

- **Persistence + readback verification is an invariant of the runner.** Unless `--do-not-persist` is given, the runner ALWAYS persists the audit and then performs a readback verification via `wl audit-show --json` to confirm the stored audit is retrievable. If either step fails, the runner exits non-zero. Use `--do-not-persist` for dry runs. The `--require-persist` flag has been removed — persist+verify is now unconditional.
- **Resilient audit persistence (P8):** the final `wl update <id> --audit-text <report>` step is the last write of the run. If it rejects the assembled verdict content (malformed JSON / validation error), `persist_audit()` never leaves the audit text field as the 43-char stub (`Audit result persisted via persist_audit.py`). It (1) runs a repair pass that salvages broken JSON fragments (valid JSON prefixes extracted; per-AC rows preserved; zero model calls) and retries once; (2) if the retry fails, persists a compact markdown fallback notice (with a clear failure notice naming the work item, so the identity/readback guards pass) and returns `PERSIST_CONTENT_INVALID` (4); (3) the runner then performs a *bounded* re-ask — at most **one** additional model call to re-emit the verdict array in valid JSON — reassembles the report and retries persistence. The repair never re-runs the full audit pipeline. If every attempt fails, `persist_audit()` returns non-zero and the run reports failure.
- **Failure-notice reports persist header-first (SA-0MW0LRBJM008Q2MC):** `wl update --audit-text` accepts only a first non-empty line of exactly `Ready to close: Yes`/`No` (otherwise `audit-invalid-first-line`). A report wrapped by `FailureNotice.wrap()` (script-failure banner on line 1) is submitted with the verdict header relocated to the top while the banner stays fully visible in the body; `wl audit-set --raw-output` keeps the original report, so `rawOutput` preservation is unchanged. When the audit-text step is rejected for a non-JSON reason (e.g. E2BIG, first-line validation), the compact fallback notice names the actual captured wl error and its remediation instead of a generic "malformed JSON" claim, and returns `1` rather than `PERSIST_CONTENT_INVALID` — `PERSIST_CONTENT_INVALID` is reserved for a genuine malformed-JSON rejection.
- **Transient classification contract (WL-0MW2F2T1I001ZNH7):** a verdict-assembly or verdict-persistence failure is **never** stored as a bare `readyToClose: false` implying a model assessment. The persisted report always keeps the wl-required `Ready to close: <Yes|No>` first line and adds a machine-readable `Audit classification: transient (<cause>)` line, where `<cause>` is one of `verdict_persistence_failure` (the compact fallback notice persisted when the full report was rejected) or `verdict_assembly_failure: <cause>` with `cause` ∈ `timeout` \| `provider_error` \| `unparseable_output` \| `concurrency_cap` (a run whose verdicts came from an infrastructure fallback marker — Phase-2 timeout, provider error, unparseable output, concurrency cap). A clean run emits **no** classification line. `persist_audit()` mirrors the report's classification line into the `wl audit-set --summary` (`Audit result persisted; transient (…)`) so a summary-only consumer can distinguish the case. No new `wl` schema/CLI field is introduced — the classification is content in the existing `rawOutput`/`summary` fields.
- **Priority normalisation (both directions):**
  - **Escalation on 'Ready to close: No' (SA-0MX3B6NEU0000HIK):** a *genuine explicit* `No` demotion (`open`/`plan_complete`) also sets priority `critical` in the same single CAS-guarded, readback-verified demotion write — no extra `wl` call, no new retry/settle path, and `--json` stays last. This applies to top-level and child items alike (the producer-review flag stays top-level-only) and is monotonic (it only ever raises to `critical`; an already-`critical` item stays `critical` in that same write, with no duplicate/conflicting write). Because `--priority` is a non-lifecycle flag (`_lifecycle_cmd_side_effect_flags`), the demotion write is never skipped as redundant even when the item already sits at `open`/`plan_complete`, so the escalation still lands. Rejection is an escalation signal: the item ranks at the top of the queue and the ship skill's critical-items gate (`check-critical-items.js`) blocks the next release until it is fixed. **Non-demoting outcomes never touch priority:** the cascade-demotion-suppressed `No` (restores the pre-audit lifecycle), infrastructure-failure/fallback-tainted restores, model timeouts, parse failures and aborted runs (state-file/signal-handler restore) all leave the item's priority exactly as it was. A parent-persisted child audit is lifecycle-neutral and never escalates.
  - **Lowering on 'Ready to close: Yes':** when the persisted report says `Ready to close: Yes` and the work item currently carries `critical` priority, `persist_audit.py` lowers it to `high` (via `wl update <id> --priority high`) before calling `wl audit-set`, so resolved items leave the critical queue. This is best-effort: a failed priority fetch/update logs a warning and never blocks persistence. It applies to both parent and child audit persistence (single `persist_audit()` entry point). It is the mirror of the escalation above, so a repaired item that failed audit and later passes leaves the critical queue.
- The persister (and the runner when persisting) call: `wl audit-set <issue-id> --ready-to-close <yes|no> --summary <text> --raw-output "<report>" --json` and return a non-zero exit code on failure. Every `wl` command built by `persist_audit` resolves the worklog store exactly like the runner's READ path (explicit `--worklog-dir` > prefix-to-sibling scan > cwd-chain > no flag) via the shared `skill.shared.status_lifecycle` helpers — the PERSIST path is cwd-independent by construction (SA-0MSKQERKH002IBLG), covering the runner parent/child path, the re-ask path, and the standalone CLI. After a successful return code, the runner calls `wl audit-show <issue-id> --json` and exits non-zero if the stored audit is null, has empty `rawOutput`/`summary`, **or the stored content does not reference the target work-item ID** (content identity check — catches a stale report persisted to the wrong item). The readback runs through the same resolved store, so it verifies against the store the audit was persisted to.
- **Child item audit persistence:** When auditing a parent work item with children, the runner also persists an individual audit report to each child work item. Each child receives a focused report covering only its own acceptance criteria. Child persistence is controlled by the same `--do-not-persist` flag — if persistence is disabled for the parent, child persistence is also skipped. Child persist failures are logged as warnings to stderr but do not prevent the parent audit from succeeding. Child readback verification is out of scope for the current release.

### Agent-mode response parsing

- Phase 2 deep analysis now runs Pi in agent mode (with `--tools`). The agent-mode
  JSON-stream output may contain additional event types (`agent_start`, `turn_start`,
  `message_start`, `tool_execution_start`, `tool_execution_end`, `agent_end`) not
  present in bare LLM pipe mode. The shared `extract_pi_text()` /
  `parse_pi_json_line()` in `skill/scripts/pi_utils.py` handle these
  transparently by extracting text content from `message_update` events (same as
  bare LLM mode), and skip user-role `message_start` events so the prompt echo is
  never mistaken for model output.
- If response parsing fails, check debug logs (use `--debug-log`) to see the raw
  agent output. The runner automatically falls back to Phase 1 results on Phase 2
  failure.
- The `_extract_json_array()` function strips prose text before/after JSON arrays,
  so it works correctly regardless of whether the model wraps its output in
  explanatory text (common in agent mode).
- **Non-string evidence tolerance (SA-0MSKM2LSP006L0K8):** Phase 2 models
  occasionally emit `evidence` as a structured JSON object (e.g.
  `{"file": ..., "line": ..., "note": ...}`) inside the verdict array instead
  of the requested `path/file:line` string. Every evidence consumer — gap
  mapping to children (`_map_gaps_to_children`), Phase 1 file-scope refs
  (`_phase1_evidence_refs`), infra-failure marker detection
  (`_evidence_has_infra_failure_markers`), report assembly, and the verdict
  re-emit prompt — normalises through the shared `_evidence_text()` helper:
  `None` → `""`, `str` → unchanged, `dict`/`list` → `json.dumps` (so embedded
  file references stay regex-salvageable), anything else → `str()`. Phase 2
  merge sites (parent deep, child deep, batch) also normalise before writing
  evidence into `ac_results`, so downstream consumers never receive a
  non-string. Verdict semantics and the conservative fail-closed gap-mapping
  behaviour are unchanged.


## False-positive screen (SA-0MST01NPD007MYG4 / SA-0MST01O4G002VPBR)

Ruff code-quality findings are screened by a single batched Pi call before they can
block closure:

- **Scope**: only findings with `linter == "ruff"` are screened; non-ruff findings
  (eslint, markdownlint, shellcheck) are never sent. When no ruff findings exist
  the screen is skipped entirely — zero Pi calls.
- **Classifications** (per finding, with a written one-line justification):
  `genuine` (real defect — stays blocking), `confident-false-positive` (rule
  misfires — eligible for config remediation), `uncertain` (caution-first —
  remains blocking).
- **Caution-first degradation**: a missing finding in the batch, an unparseable
  response, a provider error, a timeout, a concurrency-limit marker, or a
  `RuntimeError` from the Pi call defaults EVERY finding to `uncertain` — never
  `confident-false-positive` — and sets the infra-fallback flag so a verdict
  derived from the failed screen restores the pre-audit state instead of demoting.
- **Blocking decision**: only `confident-false-positive` critical/high findings
  are non-blocking (remediable); `uncertain` findings remain blocking annotated
  "candidate false positive — producer decision required".
- Surfaces in the report as a `#### False-positive screen` table under
  `### Code Quality`, and in `_build_issue_json` under
  `code_quality.false_positive_screen`.

## Ruff config remediation loop (SA-0MST01OIN008MXYT / SA-0MST01OX4007Z17C)

The justified READ-ONLY exception (SA-0MSSSNOZN000LQKR): a
`confident-false-positive` critical/high ruff finding is silenced by a MINIMAL,
surgical ruff config change, then re-scanned:

1. **Locate/create the config** (`locate_ruff_config` in
   `skill/code_review/scripts/linter_runner.py`): existing `ruff.toml`, else the
   `pyproject.toml` `[tool.ruff]` section, else a new `ruff.toml` created in the
   **per-audit target project root** (the worklog-derived owner; launched from
   the owning project this is `TARGET_PROJECT_ROOT`). The runner passes the
   resolved root as `project_root` to `run_code_quality` (SA-0MULGDABC001T11L).
2. **Minimal edit** (`apply_ruff_remediation`): `per-file-ignores` entries for the
   flagged file+rule pairs only — no sweeping rule changes, no inline source
   suppressions, no `_RUFF_SEVERITY_MAP` / `_classify_ruff` edits.
3. **Local commit** (`_commit_config_remediation`): `git add <config>` +
   `git commit` (never `git push`), message referencing the work item. A
   refusal from `main_checkout_dev_commit_refusal` (audit launched from the
   main checkout on `dev`) skips **only** this config edit and its commit — the
   chore-tracking and waiver bookkeeping after the loop still runs, so a
   passing audit reuses the CFP chores and never re-arms
   `needsProducerReview` (`SA-0MX36XCJE0088IGL`) — see the
   [main-checkout dev-commit guard](implement-skill-reference.md#main-checkout-dev-commit-guard-sa-0mwm8xzni0028sru).
4. **Fingerprint re-hash** AFTER the commit (the item-data-only fingerprint is unaffected by the config commit, but the report's Remediation loop still records the re-hashed value for auditability — see ``fingerprint_after``).
5. **Code-quality-only re-run**: `run_code_quality(fix=False, files=<the same
   resolved scope as the Phase 1 scan>)` — the pipeline is never restarted;
   remaining findings flow back through the screen. The re-scan uses the same
   scope helper as Phase 1 (SA-0MUI5ZYO6002W3KD AC5), so it cannot widen to the
   whole repository; an empty scope skips the re-scan and keeps the prior
   findings.
6. **Cap**: at most 3 config-fix iterations per audit run by default,
   env-configurable via `AUDIT_REMEDIATION_MAX_ITERATIONS` (default `3`;
   invalid values fail closed). A finding persisting past the cap stays blocking
   `genuine` annotated "remediation loop exhausted". `uncertain` and non-blocking
   (medium/low) findings never enter the loop.

Outcomes surface in the report as `#### Remediation loop` and in
`_build_issue_json` under `code_quality.remediation`.

## Bounded gap remediation (SA-0MXLP0BJ9000E00Y)

The audit is read-only, so an unmet acceptance criterion used to leave the item
stuck red until an operator ran a separate implement session (the out-of-band
pattern recorded in SA-0MSLSHK9600667FO). The audit now carries a **bounded**
remediation authority: on a `Ready to close: No` verdict whose cause is an
unmet or partial AC, it may close that gap itself, inside the audited item's own
area of influence.

### Authority and trigger

- **Standing permission.** No per-run operator confirmation for an in-scope gap;
  the closing sentence (`_CLOSING_NOT_READY` in `audit_runner.py`) is an offer,
  not a gate, and names the remediation path.
- **Trigger.** `Ready to close: No` caused by unmet/partial ACs on the audited
  item (or a child it owns). Blocking findings, a failing suite, a failed merge
  gate or an inactive child are **not** gap-remediation triggers.
- **Verdict authority is unchanged.** The runner's verdict stays canonical;
  remediation is a follow-on action on a `No` verdict and never rewrites it. A
  re-audit (subject to the freshness gate) is what moves the item forward.

### Scope boundary

The permission stops at the audited item's **own area of influence**:

1. its acceptance criteria;
2. its `Key Files`;
3. its owning repository/worktree.

A gap needing a file, module or behaviour outside that boundary is recorded as a
`discovered-from` work item (`wl create … --deps discovered-from:<id>`) and is
explicitly **not** implemented by the audit. Unrelated improvements noticed while
remediating follow the same rule — they are linked items, never scope.

### Hand-off to the implement skill

Remediation reuses the implement skill rather than duplicating it: the audit
follows `skill/implement/SKILL.md` for the **same** work item, so the worktree
lifecycle (`implement.py start <id>` → build → test → `implement.py finish <id>`)
and its confinement checks are the ones already defined there. The audit never
edits the main checkout and never restates the implement steps — see
[docs/dev/worktree-isolation.md](worktree-isolation.md) for the isolation
invariant and [docs/dev/implement-skill-reference.md](implement-skill-reference.md)
for the lifecycle detail.

### Why not a new skill

The audit skill already delegates to the implement skill's scripts and the
implement skill already knows how to close an audit-identified gap on an
already-implemented item (its steps 4.2/4.3, SA-0MSRK7AE1004AA31). The change is
therefore documentation plus operator-facing guidance — no new skill, no copied
procedure.

## Chore work-item creation (SA-0MST01PQQ009T0CI)

The ONLY relaxation of the audit's no-create rule, for tracking false positives:

- **Per applied config fix**: a `chore` work item is created via `_run_wl`
  (`wl create --issue-type chore --title <finding> --description <finding refs +
  commit sha>`) with full `--worklog-dir` resolution
  (`_resolve_worklog_flags`: explicit dir > prefix-to-sibling > cwd-chain), so
  sibling-project audits create the chore in the owning project's worklog.
- **Medium/low confident-false-positive findings**: a tracking `chore` with no
  commit link, annotated "candidate false positive — producer decision required".
- **Deduplicated** (SA-0MVZNECSD005XB42 AC1, SA-0MYASQT7Z002FVIR): each such
  chore carries the line-free identity
  `CFP-Chore-Key: <linter>:<rule>:<repo-relative-path>` in its description.
  Before creating one the runner resolves the existing chore through the
  shared identity-aware filing helper
  (`shared.finding_filing.find_existing_finding`) and **reuses** the first
  non-terminal `chore` carrying that identity, so repeated audits of unchanged
  code are idempotent (`chores_reused`) and line drift reuses the item instead
  of minting a chore. A repeat detection appends an occurrence comment
  recording the file, line and run metadata. Legacy line-bearing keys
  (`<linter>:<rule>:<file>:<line>`) still resolve to the same identity. A
  failed lookup fails safe and creates the chore. Closed/deleted chores no
  longer track a finding.
- **Waived findings are never tracked** (SA-0MVZNECSD005XB42 AC3): a finding the
  producer accepted as a false positive gets no chore and does not block. The
  waiver is recorded once with
  `python3 skill/audit/scripts/audit_waiver.py add <id> --rule <code> --file
  <path> [--line <n>] --justification "<why>"`, which comments a
  `AUDIT-FP-WAIVER: {"rule", "file", "line", "justification"}` marker on the
  audited item (`--line` omitted accepts the rule for the whole file). `<id>`
  is always the **audited item** — the item whose audit run reported the
  finding — never the tracking chore that carries the recipe text; the chore
  description labels it "the audited item" for that reason
  (RISE-0MXN61L3000515XZ). The
  worklog's `auditWaiver` column is a single-slot audit-gap waiver object the CLI
  cannot extend to a per-finding list, so the comment marker is the transport;
  `_collect_audit_waivers` also honours a `findings` list on `auditWaiver` should
  a future store persist one.
- **Never tracked**: `uncertain` and `genuine` findings get no work item.
- **Cross-family twin cross-reference** (SA-0MWE1EAR30045VHO AC2): before
  minting a NEW tracking chore the runner consults open Refactor-family items
  once per run (`wl list "Refactor-Finding-Key:" --json`) and matches on
  (rule, repository-relative path) — the line number is ignored so line drift
  cannot break the match. On a match the chore description embeds
  `Refactor-Twin: <refactor-item-id>` so the twin is visible and linked. The
  chore is still created (it carries `needsProducerReview` by design) — it is
  never auto-suppressed or auto-closed; only the cross-reference is added.
- **Fail-safe** (`chore_failures`): a `wl create` failure never reverts the
  remediation commit; the affected finding stays blocking `genuine` (demoted with
  `chore_failed`) and the failure is recorded in the report.

Chore ids surface in the report (`#### Remediation loop`) and in
`_build_issue_json` under `code_quality.remediation.chore_items` /
`.chore_failures`, alongside `chores_reused` and `waived_findings`.

## Context reduction (SA-0MSISKM8F004NW1U)

Every pi call (`_call_pi`) runs with `--no-context-files --no-skills` in both
tool-enabled and tool-less modes (SA-0MSISKM8F004NW1U). Audit prompts are fully
self-contained — they carry the read-only mandate, JSON output format, FILE
SCOPE manifest, SCANNING block, and criteria — so the global+project AGENTS.md
load and the skills section are dropped from each session's static context,
cutting per-call static context from ~14.9KB (~3.7K tokens) to ~1.7KB (~430
tokens) — an 88% reduction and a ~23x margin under the 10K-token bound
(measured via `verify_context_reduction.py check-static`, 2026-08-11). Prompts
must never depend on AGENTS.md or skill descriptions: that is an invariant of
this skill.

### Per-call timing & token capture

Every pi call records wall-clock duration (`elapsed_seconds`, all return paths),
the measured prompt size (`prompt_bytes` + `prompt_tokens_est`, captured before
launch so it survives a provider error with no usage block) and, when the pi
stream reports provider usage, the initial input-token count (`input_tokens`,
from the `agent_end` message's usage block). `_call_pi_and_maybe_log` emits one
line per call to stderr:

```text
Per-call timing: issue_id=<id> context=<context> elapsed_seconds=<seconds> input_tokens=<n> prompt_bytes=<b> prompt_tokens_est=<t>
```

`input_tokens` makes the context-reduction bound (<10K initial input tokens per
audit session) verifiable from the timing line alone; `prompt_bytes` /
`prompt_tokens_est` make a failing prompt's size comparable with a succeeding
one even when the failing stream carries no usage block (SA-0MWXYCEU800148UB,
SA-0MWXYCG1R003ZWVT).

### Verification script

`skill/audit/scripts/verify_context_reduction.py` implements the AC2/AC3 checks
as in-scope code (SA-0MSISKM8F004NW1U): `check-static` measures pi's
static-context bytes via pi's own loaders with and without the flags;
`check-sessions` extracts first-call `usage.input` from real audit-runner
session files (scoped with `--since` to sessions after the flags landed) and
asserts every session starts under the 10K bound across at least 5 distinct
items; `reaudit-sample` re-audits a deterministic sample with the current
runner and a flag-off runner copy, comparing verdicts (controlled before/after
comparison). Exit status is 0 iff all checks pass; reports are written to
`--report-dir` as JSON+Markdown for the work item's evidence record. Unit
tests: `skill/audit/tests/test_verify_context_reduction.py`.

### Recorded evidence (in-scope)

Executed reports are committed under `skill/audit/evidence/` so the
execution-dependent AC2/AC3 criteria are verifiable from repository files
(SA-0MSRVNMFW005LWZL):

- `sessions/` — AC2 `check-sessions` report (20 distinct audited items since
  2026-08-07T11:15, first-call input tokens all < 10K, regenerated
  2026-08-13).
- `static/` — AC2 `check-static` report (without flags 14,914 B ≈ 3,728
  tokens → with flags 1,721 B ≈ 430 tokens, 88.5% reduction).
- `reaudit-sample/` — AC3 controlled flags-on vs flags-off verdict comparison
  (run 1: 2026-08-10, run 2: 2026-08-11 triage re-run) with the analysis in
  `SUMMARY.md` (divergences attributed to model non-determinism, not the
  change; all per-call input tokens < 10K).

Regenerate with:

```bash
python3 skill/audit/scripts/verify_context_reduction.py --report-dir skill/audit/evidence/sessions check-sessions
python3 skill/audit/scripts/verify_context_reduction.py --report-dir skill/audit/evidence/static check-static
python3 skill/audit/scripts/verify_context_reduction.py --report-dir skill/audit/evidence/reaudit-sample reaudit-sample
```

## Session-id traceability & retention (SA-0MSNYWMJJ002CIJ7)

Every pi subprocess the audit skill spawns carries a descriptive
`--session-id`, so a session file can be traced back to the work item and
phase that produced it and resumed with `pi --session <id>` / `/resume`.
The convention follows the session-per-call precedent
(SA-0MQ6E8NCG003STJB): unique per call, dash-separated, and conservatively
prefix-scoped for cleanup.

### Session-id format

| Spawn point | Format |
|-------------|--------|
| `audit_runner.py::_call_pi` (all phases) | `audit-{issue_id}-{context}-{uuid8}` |
| `audit_runner.py::_call_pi` (project audit) | `audit-project-{uuid8}` (the repeated `project` context is deduped) |
| `audit_pr.py::run_audit_in_worktree` | `audit-pr-{wl_id}-{uuid8}` (non-dry-run only) |

`uuid8` is `uuid.uuid4().hex[:8]` — a fresh value on every call, so no two
calls ever share a session file. This preserves session-per-call isolation
and avoids the shared-session "Cannot continue from message role:
assistant" failure mode (SA-0MPFD4RWQ009AXJR). `_build_session_id()`
sanitises colons in the `context` segment (e.g. `child:SA-XXX` →
`child_SA-XXX`) so the value passes pi's `assertValidSessionId` pattern —
it must start and end with an alphanumeric and contain only alphanumerics,
`.`, `_`, and `-`.

`_call_pi()` gained an optional `session_id`/`issue_id` + `context`; when no
`issue_id` is supplied the command is byte-identical to the pre-change
invocation, so direct callers and command-construction tests are unaffected.

### Automatic retention cleanup

Pi has no built-in session retention: session files accumulate in
`~/.pi/agent/sessions/` forever. Pi nests them in per-working-directory
subfolders as `<timestamp>_<session-id>.jsonl`. After every completed
`issue` and `project` audit the runner prunes stale audit sessions:

- **Scope:** only files whose session-id segment starts with `audit-`
  (`_is_audit_session_filename`). Every other pi session — `herdr-*`,
  `legacy-*`, ad-hoc sessions — is never touched.
- **Age:** files modified more than the retention period ago are removed;
  newer files are kept.
- **Recursion:** the scan walks the session root recursively to reach the
  per-cwd subfolders.
- **Reporting:** the pruned count and reclaimed space are logged to stderr
  (`audit_runner: pruned N audit session(s), reclaimed X (retention=Dd)`).

### Configuration

| Setting | CLI flag | Env var | Default |
|---------|----------|---------|---------|
| Retention period (days) | `--session-retention-days` | `AUDIT_SESSION_RETENTION_DAYS` | `112` |
| Pi session directory | `--session-dir` | `PI_CODING_AGENT_SESSION_DIR` | `~/.pi/agent/sessions/` |

The CLI flag wins over the env var, which wins over the default. Invalid or
non-positive values fall through to the default. `--session-dir` is exported
as `PI_CODING_AGENT_SESSION_DIR` so the spawned pi subprocesses save into the
same directory the cleanup scans. `_prune_audit_sessions()` fails open: an
inaccessible or missing session directory returns `(0, 0)` and never raises.

Tests: `skill/audit/tests/test_audit_runner_core.py`
(`TestCallPiSessionId`, `TestBuildSessionIdProjectDedup`,
`TestGetPiSessionDir`, `TestPruneAuditSessions`,
`TestResolveSessionRetentionDays`, `TestRunSessionCleanup`,
`TestSessionCliFlags`).

## Relocated from SKILL.md (SA-0MWY532JA001UNRS)

Detail trimmed from the agent-facing `skill/audit/SKILL.md` during the
2026-12 size reduction. The operational brief keeps the summary; this section
preserves the exact implementation notes so nothing is lost. Sizes, section
treatments and the no-instruction-lost evidence are recorded in
[audit-skill-size-reduction-report.md](audit-skill-size-reduction-report.md).

### Verified terminal transitions

After each terminal `wl update` the runner reads the item back via
`wl show <id> --json` and confirms the status/stage actually changed to the
expected values (`completed`/`in_review`, `open`/`plan_complete`, or the
restored pre-audit state). A `wl update` that exits 0 without applying is
retried up to **3** times with short delays. If still unverified, the runner
prints a loud diagnostic, best-effort restores the captured pre-audit state and
exits **non-zero** — a passing audit can never leave an item stranded in its
pre-audit stage silently.

### Persistence ordering contract

Any `wl comment add` that records an audit result MUST be ordered **before**
`persist_audit.py` / `wl audit-set`. The persisted audit report is the record of
the audit; no separate post-persist audit-result comment is needed. A comment
added after `wl audit-set` bumps `workItem.updatedAt` via
`touchWorkItemUpdatedAt()`, which can push `updatedAt` past `auditedAt + 60 s`
and make `isAuditFresh` return stale for a just-persisted passed audit. If a
post-persist comment is unavoidable, re-verify freshness via the
content-fingerprint gate; the 30 s persistence-write tolerance on the legacy
time gate covers the runner's own writes only.

### Candidate-false-positive chore markers

Each medium/low tracking chore records, in its description:

- `CFP-Chore-Key: <linter>:<rule>:<repo-relative-path>` — the line-free dedup
  identity (legacy `:<line>` keys still resolve for re-verification);
- `Audit-Verification-Command:` — the exact `ruff check --isolated --select
  <RULE> <path>` that reproduces the finding;
- `Audit-Fingerprint:` — file hash + rule.

The re-verification sweep re-runs the verification command and closes the chore
once the finding stops reproducing. A finding the producer accepted once is
recorded with `audit_waiver.py add <id> --rule <code> --file <path> [--line
<n>] --justification "<why>"` (an `AUDIT-FP-WAIVER:` comment marker) and never
creates a chore or blocks again. `<id>` is the **audited item** (the item the
waiver applies to and whose title the finding was reported under), not the
tracking chore: the chore description says so explicitly next to the recipe.

### Per-project suite extension (F2) — configuration shape

`.pi/test-config.json` at the repo root overrides convention detection:

```json
{"suiteCommands": ["npm --silent test"], "timeoutPerCommand": 600}
```

Resolution order: extension file > npm-test convention (`npm --silent test`) >
pytest (only when the repo declares a pytest suite) + node suite dirs
(`tests/{unit,node,cli}` that exist).

### Separate-process child parsing diagnostics

The false-positive screen is implemented by `_screen_ruff_findings` in
`audit_runner.py` (context `false-positive-screen`, child-screen timeout
budget). When a separate-process child response cannot be parsed into a verdict
array, the runner issues exactly one bounded JSON re-ask (`verdict_reask`);
only on re-ask failure does it fall back to `partial`, and the explicit
`child_ac_fallback` debug-log entry records the failing `phase` plus a
truncated head+tail of the raw subprocess output (`raw_stdout_truncated`) so a
genuine format mismatch is diagnosable without demoting a valid model response.
