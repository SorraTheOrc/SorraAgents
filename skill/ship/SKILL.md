---
name: ship
description: "Canonical dev-to-main release workflow with automated gating. Use when: '/skill:ship release'."
---

# Ship Skill

Canonical agent-side dev-to-main release execution with automated gating.

## Purpose

Provide a single, deterministic release workflow: `dev` is promoted to `main` via a gated, PR-based merge. Helper functions (branch naming, validation, unmerged-branch detection, audit readiness, etc.) are internal details.

## When To Use

Execute a release (promote `dev` to `main`). Triggers: "ship it", "shipit", "ship", "release", "promote dev", "merge dev to main", "release the changes" — all map to `release`.

> **No work item is required for a release.** Running `/skill:ship release` is
> a work-item-exempt maintenance action: invoke it directly and do **not**
> create a release work item (nor ask the operator to create one). This is
> distinct from the automatic **closure** of `in_review`/`completed` work items
> performed after a verified release (Release Process step 11,
> `closeWorkItemsAfterRelease`) — that closure happens with no release work
> item existing.

## How Agents Invoke This Skill

```
/skill:ship release
```

## Prerequisites

**Node.js** 18+, **git**, **gh** CLI, **wl** CLI, **jq** CLI

## Internal Scripts and Modules

All scripts are internal implementation details — the only user-facing action is `release`. Full inventory: [docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md). Key scripts: `run-release.js` (release wrapper + gating + verified post-release tail, including the last, non-fatal dev sync), `release/merge-dev-to-main.sh` (canonical merge), `release/worklog-ref-gate.sh` (shell worklog-ref gate — mirrors the JS gate, SA-0MVO7XZAB0095R6F), `ship.js` (`pushToDev`), `git-helpers.js` (branch naming/policy), `check-unmerged-branches.js`, `check-audit-gate.js`, `check-final-validation.js` (final validation sweep), `check-critical-items.js`, `check-worklog-refs.js`, `discord-notify.js` (post-release Discord notification), `remediate-spurious-closes.js`.

> **Path resolution:** all `$(skill_path ship)/scripts/...` references in this
> document are resolved at runtime by the **`skill_path` shell shim**
> (installed at `~/.pi/agent/bin/skill_path`). When pasting code blocks into
> bash, `$(skill_path ship)` expands via the shim to the absolute skill
> directory — it works from any project CWD. Never use `./scripts/...` or
> `../` relative paths in commands. The shim mirrors the pi `skill_path`
> tool's search order (`~/.pi/agent/skills/<name>`, then `<cwd>/.pi/skills/<name>/`).

## Usage

```bash
# Execute a release (dev → main merge)
node $(skill_path ship)/scripts/run-release.js

# Print wrapper usage and exit (no gates, no merge, no side effects)
node $(skill_path ship)/scripts/run-release.js --help

# Pre-flight only: refresh in_review audits, then exit (no merge, no Code Freeze)
node $(skill_path ship)/scripts/run-release.js --refresh-audits

# Recovery: finish an already-landed release's post-release tail (no merge/PR/tag/bump/freeze)
node $(skill_path ship)/scripts/run-release.js --finish-release <version>

# Operator override: apply an explicit bump, skipping the bump evaluation
node $(skill_path ship)/scripts/run-release.js --bump minor
```

### `--bump` and the version bump evaluation

`--bump patch|minor|major` keeps its original meaning and **precedence**: an
explicit `--bump` is an operator override, so the agent skips the [version bump
evaluation](#version-bump-evaluation) and forwards the flag unchanged to
`release/merge-dev-to-main.sh` (whose own default remains `patch`). Without an
explicit flag the agent evaluates the release and chooses the bump — patch
automatically, minor/major only after producer approval in the session.

### Fail-fast argument handling

The wrapper strictly validates its own arguments **before** the Code Freeze
marker, project-root resolution and every gate (SA-0MV0PZYMI004SUFR):

- `--help` / `-h` print the wrapper usage and exit **0** without invoking any
  gate, merge script, `wl`, git mutation, Discord notification, or close
  command.
- An unrecognised flag (or a value-taking flag with a missing value) exits
  **13** with usage text and runs nothing. Unknown flags are **never**
  forwarded to the canonical merge script.

This closes the 2026-10-09 incident where `--help` was forwarded to
`merge-dev-to-main.sh` (which printed its usage and exited 0 without merging)
and the wrapper's post-release tail then closed 98 work items against the
already-shipped `v0.1.18` tag. See the [newly-created-tag gate](#newly-created-tag-gate-exit-14)
below for the second layer of protection.

### Pre-flight audit refresh (`--refresh-audits`)

A large backlog of missing/stale audits can make the in-gate remediation
(SA-0MUOO5V0P00461X8) slow even though it is bounded. Run the
**pre-flight-only** refresh first:

```bash
node $(skill_path ship)/scripts/run-release.js --refresh-audits [--dry-run]
```

It refreshes the audits for `in_review` items (children included) using the
same bounded remediation, then exits **without merging and without setting the
Code Freeze marker** (SA-0MUOO5VMH005VF69). Exit code 0 when nothing remains;
12 when items still need attention. `--dry-run` reports the plan without
invoking the audit runner. After a successful refresh, run the normal release;
the gates then find fresh audits and do little work.

### Narrow audit bypass (`--skip-audit-remediation`)

`node $(skill_path ship)/scripts/run-release.js --skip-audit-remediation` skips
only the **in-gate** audit re-audit attempts (SA-0MUOO5WV0006D7UD). Every
in-scope item must still have a passing audit (`readyToClose === true`), so a
missing/stale/failing audit still blocks the release — with the offline-refresh
guidance. Unlike `--skip-checks`, it does **not** bypass the unmerged-branches,
critical-items, worklog-refs, producer-review, or final-validation gates. It is
not forwarded to the merge script. Typical use: run `--refresh-audits` first,
then `--skip-audit-remediation` for the release so no gate ever spawns an audit.

### Partial-release recovery (`--finish-release <version>`)

A release can land on `main` — merge, PR and tag pushed — while its
post-release tail never ran, leaving shipped items at `completed/in_review` and
the announcement unsent (the 2026-11-26 `v0.2.0` case). Re-running the normal
release cannot fix this: the released tag already exists, so the
[newly-created-tag gate](#newly-created-tag-gate-exit-14) refuses the run with
exit **14** by design (SA-0MV13B5WO008CYXA).

```bash
node $(skill_path ship)/scripts/run-release.js --finish-release <version>
```

This recovery entry point runs **only the verified post-release tail** — verify
merge → Discord notification → close work items → branch cleanup → sync `dev`
last — through the shared `runVerifiedPostReleaseTail()` helper. It performs
**no merge, no PR, no tag creation, no version bump and no Code Freeze marker**,
and it exits **before** any gating check, so it can complete a partially-applied
tail even while other gates would fail.

Provenance is proven differently on this path. A normal release proves *this*
run created the tag from a pre-run `git tag --list` snapshot; the recovery path
cannot, because the tag already exists. Instead, `verifyReleaseMerge()` must
prove the release landed — the tag `v<version>` exists on `origin` **and** its
commit is an ancestor of `origin/main` — and only then is the tail told
`{ tagCreatedByThisRun: true }` explicitly. `sendReleaseNotification` keeps
failing closed by default, so a pre-existing tag is never announced on the
normal path (SA-0MV0QEI3Q0063KH3); the recovery path announces only a
*verified* release.

**Idempotency.** Re-running is safe for the closure: items already carrying the
`Shipped in v<version>` marker are skipped, never re-closed or re-annotated. The
notification is at-most-once: a re-run re-announces, which is documented and
accepted (no dedupe store is added — explicitly out of scope).

Exit codes: **0** tail completed; **11** merge verification failed (nothing is
notified, closed, cleaned up or synced); **13** invalid/unknown argument
(nothing executed).

For programmatic access to internal helpers (used by the implement workflow),
import the modules from the skill directory resolved via `skill_path` (e.g.
`$(skill_path ship)/scripts/ship.js`):

```javascript
import { pushToDev } from '<skill-path>/scripts/ship.js';  // <skill-path> = $(skill_path ship) resolved via the tool
const result = pushToDev('origin');
if (!result.success) { /* handle failure, e.g. create a merge-conflict work item */ }
import { makeBranchName, validateBranchName, isBranchBlocked } from '<skill-path>/scripts/git-helpers.js';  // <skill-path> = $(skill_path ship)
makeBranchName('SA-001', 'fix-login-bug');     // → 'wl-SA-001-fix-login-bug'
validateBranchName('wl-SA-001-fix-login-bug'); // → { valid: true }
isBranchBlocked('main');                       // → true
```

## Version bump evaluation

**Agent step 0 — runs before any gate and before any git mutation.** Judge the
release's importance from the items being shipped and choose exactly one bump:
`patch`, `minor` or `major`. A `patch` proceeds automatically; a `minor` or
`major` is applied only after the producer approves it **in this PI session**.

### Gather the evidence (read-only)

```bash
node $(skill_path ship)/scripts/release/bump-preflight.js
node $(skill_path ship)/scripts/release/bump-preflight.js --json   # structured
```

The preflight lists every release candidate (`stage: in_review`) with its id,
title, type, priority, `## Impact` (or user story) and a short description
excerpt, plus the current version and the exact `patch`/`minor`/`major`
outcomes. It gathers and renders only — no judgement, no mutation. An empty or
unreadable candidate set reports `patch` with a warning and never blocks a
release.

### Judge the release (content-based rubric)

Judge from the items' **content** — the `## Impact`, user story and description
— and never from `issueType`, a label or a mechanical classifier:

| Bump | When the release… | Typical evidence |
| --- | --- | --- |
| `patch` | only fixes, documents or maintains existing behaviour | bug fixes, docs, refactors, dependency/tooling chores |
| `minor` | adds meaningful new capability without breaking existing behaviour | a new user-facing feature, command, flag, API or workflow step |
| `major` | breaks, removes or incompatibly changes existing capability | removed/renamed command or flag, changed default behaviour, breaking API or file-format change |

A `minor` needs at least one item whose Impact describes capability a user can
newly do or see. A `major` needs evidence that existing users' behaviour or
workflow changes incompatibly. When genuinely torn between patch and minor,
propose minor: the producer can decline, whereas an under-claimed patch bump
silently misrepresents the release.

### Patch: auto-proceed

No producer interaction. Run the release normally — `--bump patch` is the
default of both `run-release.js` and `merge-dev-to-main.sh`.

### Minor/major: ask the producer in the session

Print the full justification before asking:

- every contributing item's id and title, and why it warrants the bump;
- the proposed `old → new` version (e.g. `0.1.29 → 0.2.0`);
- the evidence used (the Impact/user-story text behind the call).

Then **ask the producer in this session** and wait. Until the answer is
received, apply **no** git mutation: no merge, no tag, no PR, no worklog close
and no `run-release.js` invocation.

- **Approved** → run the release with the approved bump:
  `node $(skill_path ship)/scripts/run-release.js --bump <approved>`.
- **Declined** → do not apply it. Record the decision and the producer's
  preferred bump (usually `patch`) in the session output and in a
  `wl comment add` on the release's work item (when one exists), then release
  with the preferred bump.
- **No producer available (headless / automated dispatch)** → never
  self-approve. Record the justification, set `needsProducerReview` on the
  release's work item (or comment and stop when there is no release item) and
  **stop** without any git mutation.

The pure rules (`shouldAskProducer`, `buildJustification`, `resolveApproval`)
live in `$(skill_path ship)/scripts/release/bump-decision.js`, so the
auto-proceed vs approval-pending decision is code rather than prose.

### Record the decision

Record the proposed bump, its justification and the producer's decision in the
session output and — for an item-linked release — in a `wl comment add`
comment, so the version choice stays auditable.

### Overrides and interactions

- An explicit `--bump <type>` is an operator **override**: it keeps its current
  meaning and precedence and skips the evaluation entirely.
- `--skip-checks` bypasses the branch/critical gates only; it does **not**
  bypass the evaluation or the approval gate for a non-patch bump.
- `--refresh-audits` refreshes audits and exits without merging — no bump is
  evaluated or applied.

## Gating

The `release` action runs six gating checks before merging `dev` to `main`:

> **Strict audits only (SA-0MW0JJ36Z000AF57).** Every audit the gate runs
> (remediation, final validation, refresh) passes `--strict`, and the surfaced
> manual remediation commands include `--strict`. A permissive audit pass (one
> that excused unrelated unit failures) therefore never satisfies the release
> gate, and a strict run never reuses a stored permissive “Yes” (it re-runs).

1. **Unmerged branches check** — abort if feature branches pending; exit 3.
2. **Audit readiness gate** — verifies **top-level** `in_review` items (`parentId == null`) pass audits; exit 6. Child items are covered by their parent's audit and never block. Missing/**stale**/transient audits (stale = the verdict predates the item's last update; transient = timeout, provider error, FailureNotice) are **auto-remediated conservatively**: the gate re-runs `audit_runner.py issue <id>` and re-checks `wl audit-show`, blocking only if the item still fails after the re-run; successfully-remediated items are reported separately. This applies the **same staleness semantics as the Step-3.7 final-validation sweep** (SA-0MUOO5UEB008RXBP) so a stale failing verdict can no longer kill the release at Step 2 before the staleness-aware sweep runs. Genuine (fresh) "not ready to close" verdicts block immediately with **no** re-audit attempt. A remediation-runner failure is treated as blocking with the manual remediation command surfaced — never silently passed. In-gate remediation is **bounded** (SA-0MUOO5V0P00461X8): per-item timeout `SHIP_AUDIT_REMEDIATION_TIMEOUT_MS` (default 29 min — strictly below the budget — clamped to the budget's remaining wall clock so one attempt cannot exhaust the whole budget), total wall-clock `SHIP_AUDIT_REMEDIATION_BUDGET_MS` (default 30 min), and attempt cap `SHIP_AUDIT_REMEDIATION_MAX_ITEMS` (default 5). When the budget is exhausted the remaining items block with an offline-refresh instruction (`audit_runner.py batch`) instead of being reported as "not ready to close"; a remediation timeout is classified distinctly from a genuine verdict. Before re-auditing a time-stale item, the gate asks the audit runner **read-only** (`audit_runner.py check-freshness <id> --json`, SA-0MUOO5W8J001DYTI) whether the stored content fingerprint still matches: a content-unchanged audit is treated as fresh (no re-audit), while a content-changed or legacy (fingerprint-less) audit remains remediable. Content-fresh audits are trusted regardless of `updatedAt`, and the same contract resolves in-gate remediation (SA-0MVTU2643004QTQN): when `issue <id>` short-circuits on a content-fresh audit and leaves a passing-but-time-stale verdict, the gate reports the item as passing (naming the content-fresh basis) instead of blocking; only a content-changed or unconfirmable audit blocks, with the real condition and the `audit_runner.py issue <id> --force` remedy.
3. **Critical-items gate** — abort if non-terminal critical items exist; exit 7.
4. **Worklog refs gate** — abort if genuine *dangerous* worklog refs remain (orphan `refs/worklog/*` refs that do not carry the worklog data file); exit 8. `wl sync` bookkeeping refs (`refs/worklog/data`, `refs/worklog/fetched-check`, `refs/worklog/tmp-reauthor`, any ref holding `.worklog/worklog-data.jsonl`) and remote-tracking mirrors (`refs/worklog/remotes/**`) never block. The shell merge script applies the identical rule via `release/worklog-ref-gate.sh`, which mirrors `check-worklog-refs.js` (SA-0MVO7XZAB0095R6F).
5. **Producer-review gate** — abort if **top-level** items need producer review; exit 9. Child items (covered by their parent's review) never block.
6. **Final validation sweep** — exit 12. Sweeps **all** `in_review` items but resolves child scope first (SA-0MU2OY1N9000XL2H): a child is **covered** (skipped) when its nearest `in_review` ancestor has a passing audit (`readyToClose === true`), and **excluded** (skipped) when its parent is deleted or not `in_review` (out of the release scope). Uncovered children and top-level items are validated independently; blocking items are those with a missing/stale/failing audit or `needsProducerReview === true`. Missing/stale/transient audits are auto-remediated via `audit_runner.py issue <id>` and re-checked; genuine "not ready to close" verdicts block immediately. Remediation is bounded by the same `SHIP_AUDIT_REMEDIATION_*` budget as Step 2 (SA-0MUOO5V0P00461X8); exhaustion blocks the remaining items with an offline-refresh instruction. Covered and excluded children (with their parent ids) are reported.

   **Child override / escalation (SA-0MUJLWPB10038Z8Q):** a child flagged `needsProducerReview=true` is resolved against its parent's readiness rather than blocking unconditionally. An **uncovered** child (no audit-ready `in_review` ancestor) **escalates**: the flag is set on the nearest `in_review` ancestor with a comment enumerating the child id(s), and the ancestor blocks this gate (exit 12) — so genuine producer attention still stops the release. A **covered** child is reported as a planned override; the close step (step 11) clears its flag (authorised by the parent's passing audit) and closes it. Escalation is never authorised by status alone. `--dry-run` reports the planned overrides/escalations without mutating the worklog.

All gates bypass with `--skip-checks`. CI is **optional**: PR status checks must pass if present; none → merge proceeds without waiting.

### Code Freeze

While a release runs, the ship skill sets a **Code Freeze marker** at `.worklog/code-freeze.json` (contract WL-0MSBU4KMA004PKSR), written **before** gating and cleared on **every** exit path (success, failure, abort, `--dry-run`, gating failures) via `try/finally` + an `EXIT` trap. While present, the implement skill refuses to start new implementation (fail-open: missing/corrupt marker never blocks). Stale markers can be removed by deleting the file. Schema: [docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md).

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success — a normal release completed, or (for `--finish-release <version>`) the verified post-release tail completed with no merge/PR/tag/bump/freeze |
| 1 | General error — including a **release script that terminated without an exit status**: killed by a signal (OOM killer, operator kill) or a spawn that never started (`EAGAIN`/`ENOMEM` under host pressure). The wrapper fails closed — it runs the same recovery as the timeout path (restore the start branch, delete/name this run's orphan `release/dev-to-main-*` branch), names the signal or spawn error, and exits 1 rather than reporting an unrun release as successful (MS-0MX6N0WQ6003ZWVW) |
| 2 | Missing release script |
| 3 | Unmerged branches found |
| 4 | PR merge failed |
| 5 | Reserved — **no longer emitted**: a `dev`-sync failure at the end of the verified post-release tail is non-fatal (the release already landed) even after the transport-only retries (3 attempts, exponential backoff); the wrapper warns, names the attempt count and prints the recovery command (`git push origin dev`) |
| 6 | Audit gate failure — top-level `in_review` item(s) lack a passing audit after conservative auto-remediation (missing/stale/transient audits are re-run automatically; genuine "not ready to close" verdicts block immediately) |
| 7 | Critical-items gate failure |
| 8 | Worklog-ref gate failure |
| 9 | Producer-review gate failure — top-level `in_review` item(s) flagged for producer review (`needsProducerReview != false`) |
| 10 | Release script timed out and was terminated (`SHIP_RELEASE_TIMEOUT_MS`, default 3 600 s = 60 min; the canonical merge script's full-suite step takes ≈ 1 982 s). The wrapper then restores the checkout to the branch it started on and deletes this run's orphan `release/dev-to-main-*` branch when it is unpushed and not backed by an open PR, naming what it restored and what it deleted (or refused to delete, with the reason) in the message |
| 11 | Release merge verification failed (no verified dev→main merge). Also the `--finish-release <version>` failure exit: nothing is notified, closed, cleaned up or synced |
| 12 | Final-validation gate failure — top-level or **uncovered child** `in_review` item(s) have missing/stale/failing audits or a producer-review flag after conservative auto-remediation (children covered by a passing `in_review` parent audit, or excluded because the parent is deleted/non-`in_review`, never block) |
| 13 | Invalid argument — an unrecognised flag, a missing value, or an invalid/missing `--finish-release <version>`; wrapper usage printed and nothing executed (no gate, merge, `wl`, git mutation or notification) |
| 14 | No newly-created release tag — the released version tag already existed before this run (or the pre-run tag snapshot could not be read); all post-release steps refused |

**Missing-script fail-fast (SA-0MUIVIJFT0009ZNV):** `run-release.js` resolves the canonical release script **before** the gating checks. When no script exists it exits 2 immediately and runs no git or live-`wl` gate commands — keeping the missing-script safety path cheap, deterministic, and free of worklog side effects.

### Newly-created-tag gate (exit 14)

Before the merge script runs, the wrapper snapshots the existing git tags
(`snapshotReleaseTags()`). After the merge, the released version (read from
`git describe --tags --abbrev=0`) is trusted **only** when its tag was absent
from that snapshot; otherwise the wrapper exits **14** and runs no post-release
step (no Discord notification, no `closeWorkItemsAfterRelease`, no branch
cleanup, no `dev` sync). An unreadable snapshot also fails closed with exit 14. This is
strictly additional to `verifyReleaseMerge` (exit 11): both the newly-created
tag and the origin/ancestor checks must hold before any item is closed
(SA-0MV0PZYMI004SUFR).

## Release Process

```bash
node $(skill_path ship)/scripts/run-release.js
```

**Agent step, before the script runs — version bump evaluation.** After any
`--refresh-audits` pre-flight and *before* invoking the release script, the
agent runs the read-only preflight (`release/bump-preflight.js`), judges the
release from the shipped items' content and settles the bump: `patch` proceeds
automatically, `minor`/`major` need the producer's in-session approval (see
[Version bump evaluation](#version-bump-evaluation)). An explicit `--bump`
overrides it. No git mutation happens before the choice is settled.

0. **Locate the release script (fail-fast, SA-0MUIVIJFT0009ZNV)** — resolves the canonical release script (skill-level or repository-level) **before** the gating checks and exits 2 immediately if absent; no git or live-`wl` gate commands run.
1. **Unmerged branches check** — abort if branches pending; `--skip-checks` bypasses.
2. **Pre-flight checks** — verify `gh`, `wl`, clean worktree.
3. **Critical-priority items check** — exit 7 if non-terminal critical items exist.
4. **Final validation sweep** — exit 12 if any top-level or **uncovered child** `in_review` item has a missing/stale/failing audit or a producer-review flag after auto-remediation. Children covered by a passing `in_review` parent audit, or excluded (parent deleted / not `in_review`), are skipped and reported.
5. **Merge commit** — fetch dev/main, `--no-ff` merge commit, then **regenerate derived version files**: when `package.json` declares a `scripts.build` command, `merge-dev-to-main.sh` runs `npm run build` on the merged tree and commits the regenerated **tracked** files (subject `Regenerate derived version files for v<version>`) so consumer repos' derived version files (e.g. ContextHub `src/version.ts`) match the bumped `package.json` (SA-0MV7WAUHZ009UWY2). Runs only on a real release (never `--dry-run`), post-bump and pre-tag, and is **non-fatal**: a failed build logs `Warning: derived version file regeneration failed (continuing with release)` and the release proceeds — mirroring the CHANGELOG step. Repos without a `build` script are unaffected; only already-tracked files are committed (`git add -u`, so `dist/` droppings are never staged). **Submodule pointers and their pins are restored:** any staged gitlink (index mode `160000`) is restored to its recorded entry before committing, and any staged tracked pin file the build rewrote to record the advanced submodule SHA (e.g. main-street's `configs/engine-pin.json`) is restored with it — so a build that advances a submodule checkout (main-street's `engine:sync` moving `./core`) can never bump a pointer **or** leave a pin that disagrees with the recorded pointer in this commit. The rule is generic (derived from the recorded/advanced SHA pair only — no pin path list), a pin the release bumped itself is preserved (the restore returns to `HEAD`), and the regeneration line names the restored paths (SA-0MVO274QN006GXGQ, SA-0MW6LOXBO0008706). **Build/type-check gate (fatal, SA-0MWKQ5TXL005CLX5):** after regeneration and before the tag, `merge-dev-to-main.sh` runs `assert-build.mjs`, which runs the repository's build (`package.json` `scripts.build`) on the merged tree and **blocks the release** on failure — the regeneration step's non-fatal contract covers only committing regenerated files, never publishing a tree that does not build. The gate is a no-op when there is no `scripts.build`; `SHIP_BUILD_SKIP=1` bypasses it (logged; not recommended). This is a distinct assertion from the full-suite gate because test runners transpile without type-checking (see [Full-suite gate at release time](#full-suite-gate-at-release-time)).
6. **PR creation** — push `release/dev-to-main-<timestamp>`, create PR to `main`.
7. **Status check wait & merge** — if the PR has status checks, wait for them (default 10 min) following the shared [background job etiquette](../shared/background-job-etiquette.md) (completion-aware wait via `wait_for_job.py`, not a fixed `sleep N` poll), then `gh pr merge --merge --delete-branch`; no checks → merge immediately; `--force` skips the wait.
8. **Audit logging** — record merge hash, PR URL in worklog.
9. **Verify the release merge (gating)** — `verifyReleaseMerge(version)` (SA-0MSJ2XMQL006CVQS): close only after the release landed on main — tag `v<version>` exists on origin AND is an ancestor of `origin/main`; else exit 11, no items closed. **Newly-created-tag gate (SA-0MV0PZYMI004SUFR):** the version tag must additionally be absent from the pre-run `git tag --list` snapshot — a tag that already existed (e.g. `v0.1.18` read by `git describe`) means this run produced no release, so all post-release steps are refused with exit 14.
10. **Discord notification (non-blocking)** — `sendReleaseNotification({version, prUrl, projectRoot}, {preRunTags})` posts version, tag (`vX.Y.Z`), release date, PR URL, the configured call-to-action (`cta`), and the new version's changelog section from `CHANGELOG.md` to a configured Discord channel via webhook. Runs only after merge verification (never on `--dry-run` or failed releases). **Provenance guard (SA-0MV0QEI3Q0063KH3 AC5):** the notifier independently refuses to send when the resolved version's tag already existed before the run (or the pre-run tag snapshot could not be read), returning `notified: false` before resolving the webhook — defence in depth beneath the Step 9 newly-created-tag gate so a stale tag can never be announced. Failure (network, HTTP error, timeout) logs a warning and never changes the release exit code. See [Discord release notification](#discord-release-notification).
11. **Close work items (non-blocking)** — `closeWorkItemsAfterRelease(version)`: close `in_review`/`completed` items with `needsProducerReview === false`. A child flagged `needsProducerReview=true` whose nearest `in_review` ancestor is audit-ready (`readyToClose === true`) is **overridden**: the flag is cleared via `wl update <child> --needs-producer-review false`, an explanatory comment naming the authorising parent is added, and the child is closed (SA-0MUJLWPB10038Z8Q AC1). The override is authorised **only** by the parent's passing audit — never by status alone (AC3); items with `null`/`undefined` flags, or `true`-but-uncovered, are skipped + logged. A candidate whose `--force` close would sweep descendants **outside** the candidate set is refused and reported (SA-0MU2OY1N9000XL2H AC9/AC10); a descendant held back solely by `needsProducerReview=true` is reported with a distinct `descendant(s) need producer review` reason rather than the generic collateral list (SA-0MUJKPDAA002VVDP AC2). **Fallback cascade (SA-0MUR7Y3BJ004FGPP recurrence):** a candidate whose audit is passing (`readyToClose === true`) but whose subtree still holds non-terminal descendants — the case produced when the audit was recorded outside the runner via `wl audit-set` — is **cascade-closed**: each non-terminal descendant is set to `completed`/`done` with a comment naming the authorising parent + audit timestamp, then the parent is closed. Authorised by the passing audit verdict only; a candidate without a passing audit is still refused, and a per-child cascade failure leaves that child as collateral so a partial subtree is not force-closed. Under `--dry-run` no override, cascade, or close mutation is performed; the planned actions are reported. **Close verification (SA-0MUXA5ZNZ0019QY5):** every attempted close is re-read through an injectable verification boundary (`getCloseStateFn`, default `getItemLifecycle`); an item counts as closed only when its persisted lifecycle is `status: completed` **and** `stage: done`. A close that exits 0 but does not persist — the concurrent-`wl sync` lost-update race (WL-0MUXA5RI2009EUTJ) — is retried once and re-verified; if it is still not terminal (or the state read throws/returns `null` — fail-safe) the item is listed in `unclosedCount`/`unclosedItems` by id, `success` is `false`, and the summary never claims blanket success. The step remains non-blocking: unclosed items are reported, not fatal. **Idempotency (SA-0MUECDK14002J37J):** an item already carrying this version's `Shipped in v<version>` close marker is skipped — never re-closed and never re-annotated — and reported in `alreadyShippedCount`/`alreadyShippedItems`; the match is version-exact (`v0.1.1` never matches `v0.1.18`), and an unreadable marker source (injectable `getCommentsFn`, default a read-only `wl comment list`) is fail-safe (warn + keep the close, never block a release). Because `wl close --force` already annotates every descendant, only the topmost closable item of a subtree issues a close command; its swept descendants are verified but never re-closed, so one sweep yields exactly one close comment per item.
12. **Post-release branch cleanup (non-blocking)** — `runPostReleaseCleanup()` prunes merged local branches and stale remote branches; failures are logged as warnings and never change the release exit code.
13. **Sync dev with main (LAST, non-fatal)** — `syncDevWithMain()`: fetch, checkout `dev`, merge `origin/main`, push. Runs **after** the verified tail, so the only network-dependent step can never suppress the notification, closure or cleanup: a failure logs a loud `⚠️` warning naming the error and the exact recovery command `git push origin dev`, and leaves the exit code at 0. Exit code 5 is **reserved** and no longer emitted by a full release. Release ops run from the **main checkout**, not worktrees. **Transport retry (SA-0MWXMTQ4Q001N0WJ):** transport-class failures (connection reset / closed by remote host, `RPC failed`, early EOF, TLS/proxy, DNS resolution, timeouts) are retried with exponential backoff — default 3 attempts, waiting 500 ms then 1 000 ms (attempts/backoff/sleep injectable) — and every retry replays the full fetch → checkout → merge → push sequence from a fresh `git fetch origin --prune`. Classification is a strict allowlist because the sequence is not idempotent: deterministic failures (merge conflict, non-fast-forward rejection, missing ref) and anything unrecognised abort on the first attempt. The result names the attempt count and the last error, and the tail surfaces how many attempts a successful sync needed.

Steps 9-13 are the shared `runVerifiedPostReleaseTail({ version, prUrl, projectRoot, dryRun })` helper, reused verbatim by the `--finish-release` recovery entry point.

### Version source convention (SA-0MVN2B0DJ00135W0)

The release bumps the repository's version by convention: `package.json` at the
repository root when it declares a version, else `pyproject.toml`'s
`[project].version` — so a Python-only repo (no `package.json`) releases through
the same canonical pipeline. `release/bump-version.js` resolves the source and
rewrites only the matching value (line-based and `[project]`-scoped: comments,
key order, quoting and line endings are byte-identical afterwards; `--dry-run`
writes nothing), and `merge-dev-to-main.sh` stages whichever file was bumped
(`VERSION_FILE`), keeping the bumped version when the dev-merge conflicts on it.

Unsupported layouts fail the release with a combined, actionable message naming
both candidate files: a missing or `dynamic = ["version"]` project version, a
legacy `[tool.poetry].version`, or neither file present. The bump helper's own
diagnostics are echoed into the release log (they used to be discarded). Tag,
CHANGELOG and derived-file steps are unchanged — a repo without `package.json`
simply skips derived-file regeneration (non-fatal).

### Discord release notification

After a successful, verified release the ship skill posts release details + changelog to a Discord channel (SA-0MSQ6K7Z1002H14Z).

**Config schema** — the webhook URL is read from `discord.webhook_url`:

```yaml
# <project>/.worklog/config.private.yaml (per-project, secret — gitignored)
discord:
  webhook_url: https://discord.com/api/webhooks/<id>/<token>
```

```yaml
# <project>/.worklog/config.yaml (per-project, tracked — non-secret settings only)
discord:
  webhook_url: https://discord.com/api/webhooks/<id>/<token>
```

```yaml
# ~/.pi/agent/config.yaml (global fallback — preferred for shared setups)
discord:
  webhook_url: https://discord.com/api/webhooks/<id>/<token>
```

```yaml
# <project>/.worklog/config.yaml (tracked, optional) — project elevator pitch
projectDescription: A short 2–3 sentence summary of what the project is.
```

```yaml
# <project>/.worklog/config.yaml (tracked, optional) — call-to-action
cta: "[Play the alpha](https://example.com). Provide feedback in [Discord](https://discord.gg/example)"
```

- **Precedence (AC2):** per-project `.worklog/config.private.yaml` (gitignored secret) first; then `.worklog/config.yaml` (tracked); then global `~/.pi/agent/config.yaml` fallback. The first file that defines `discord.webhook_url` wins. Neither set → the step is skipped with an info log and the release completes normally (no error). The top-level `projectName`, `projectDescription` and `cta` scalars use the **same private → project → global precedence**.
- **Project pitch (`projectDescription`):** an optional top-level scalar resolved with the **same private → project → global precedence as `projectName`**. When unset, a 2–3 sentence pitch is generated via the shared provider-configurable LLM caller (`scripts/llm.js`) from the leading `README.md` prose (the block before the first `##` heading, capped at ~1000 characters). The caller defaults to the DeepSeek API (`DEEPSEEK_API_KEY`); set `LLM_BASE_URL`/`LLM_MODEL` to use the local proxy's `author` model (see [LLM caller configuration](#llm-caller-configuration-sa-0mx10flai002lebe)). When generation is unavailable — no configured key for the default provider, LLM/network error, or missing/unreadable README — the pitch paragraph is omitted and the notification still sends. The pitch is generated on the fly and never written back to `config.yaml`.
- **Call-to-action (`cta`):** an optional top-level scalar resolved with the **same three-layer precedence as `projectName`/`projectDescription`**. When set, it is emitted as its own embed paragraph, after the intro block (pitch → focus → `**<projectName> v<version>**` line) and immediately before the changelog. Markdown link syntax is preserved verbatim. When unset, empty or malformed/unreadable, the paragraph is simply omitted and the notification still sends — a bad CTA never fails the release.
- **Gitignored private file:** `.worklog/config.private.yaml` is explicitly gitignored (see `.gitignore`). An example template is provided at `.worklog/config.private.yaml.example` — copy it and fill in your webhook URL.
- **Non-blocking (AC3):** a failed or slow webhook POST logs a warning and does not change the release exit code; an already-landed release is never failed by a notification failure.
- **Description composition:** the embed description is composed of paragraphs in this order: (a) the project elevator pitch, (b) the release focus (extracted from the `> **Release focus:** …` marker generated under the version heading by `generate-changelog.js`), (c) the `**<projectName> v<version>**` line, (d) the configured `cta` call-to-action, and (e) the changelog section. Absent pitch/focus/cta paragraphs are omitted, and the focus marker line is removed from the changelog body so the text is not duplicated. The truncation limit below applies to the fully-composed description, CTA included.
- **Discord limits (AC4):** the fully-composed embed description is truncated to ≤ 4096 chars with an ellipsis marker.
- **Secret:** the webhook URL contains an auth token — do **not** commit it to a repository. The recommended location is `.worklog/config.private.yaml` (per-project, gitignored); the global `~/.pi/agent/config.yaml` is also supported as a fallback. Never store the webhook in `.worklog/config.yaml` (tracked).
- **Migration:** an existing global `discord.webhook_url` in `~/.pi/agent/config.yaml` can be moved to `.worklog/config.private.yaml` for per-project isolation; the global fallback remains supported.

#### Test isolation (mandatory)

Close-work-items unit tests must **never mutate the live worklog** (SA-0MSJ2XMQL006CVQS): `closeWorkItemsAfterRelease` accepts injectable `getCandidateItemsFn`/`runCloseCommand`/`getCommentsFn` boundaries; tests must inject fakes (or mock `wl`) and never call it with the default boundary outside a real, verified release. The post-close verification boundary `getCloseStateFn` (default `getItemLifecycle`, a live `wl show`) and the idempotency boundary `getCommentsFn` (default a live `wl comment list`) must also be injected in unit tests so the suite never reads the live worklog (SA-0MUXA5ZNZ0019QY5, SA-0MUECDK14002J37J).

### Remediation sweep: test-spuriously-closed work items

If the test-isolation bug recurs (items closed "Shipped in v1.0.0"/"v1.2.3" that never shipped), run the idempotent sweep from the main checkout: `node $(skill_path ship)/scripts/remediate-spurious-closes.js` — deletes close comments authored by `worklog` with exactly those reasons and restores each item to `status=completed, stage=in_review`. Legitimate close comments (real versions) are never touched; re-running after success is a no-op. Details: [docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md).

### LLM caller configuration (SA-0MX10FLAI002LEBE)

Release-time text generation (Discord project pitch and release focus) uses the shared provider-configurable caller `scripts/llm.js`. Resolution precedence per axis: **explicit opts > environment > DeepSeek default** — `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY_ENV` (key env var name) and `LLM_TIMEOUT_MS` (ms, default 30000). With nothing configured the caller keeps the historical DeepSeek behaviour (`https://api.deepseek.com/chat/completions`, `deepseek-chat`, `DEEPSEEK_API_KEY`).

To use the local proxy's keyless `author` model (no `DEEPSEEK_API_KEY` needed):

```bash
LLM_BASE_URL=http://localhost:8000/v1 LLM_MODEL=author /skill:ship release
```

The base URL is normalised so `/v1` joins without duplicating the segment (`http://localhost:8000/v1` → `http://localhost:8000/v1/chat/completions`). A custom endpoint is keyless-capable: `Authorization: Bearer …` is only sent when a key is resolved for the selected provider (set `LLM_API_KEY` to authenticate), so a stale `DEEPSEEK_API_KEY` never reaches the proxy. Any failure still returns `null` and never blocks the release. Full table: [docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md).

## Fallback: Human Release Manager

For repos where the automated merge is unsuitable, follow [`docs/dev/release-process.md`](../../docs/dev/release-process.md).

| Approach | Description | When to use |
|----------|-------------|-------------|
| **Automated script** | `node $(skill_path ship)/scripts/run-release.js` manually | Script available |
| **Direct merge** | `git checkout main && git merge origin/dev --no-ff` | No branch protection on main |
| **Manual PR** | Temp branch with merge result, open a PR | Human review desired |

### Pre-merge checklist

1. No open merge conflicts `dev`↔`main`. 2. No open critical items (automated; `--skip-checks` bypasses). 3. Configured CI checks pass (step 6); no CI → satisfied. 4. `CHANGELOG.md` auto-generated by the release script.

### Full-suite gate at release time

The full suite is verified on the merged dev→main tree by the release script
(`scripts/release/merge-dev-to-main.sh`): after merging `origin/dev` and all
tree-modifying release steps (version bump, CHANGELOG, derived files), it runs
`run_tests.py --scope full --strict-git-env` (via the [test skill](../test/SKILL.md) — `/skill:test` —
runner) and **blocks the release** (exit
non-zero, before tagging/PR) when the merged tree is red (SA-0MVECQUGF0064U81).
`SHIP_TEST_SKIP=1` bypasses (not recommended; the hook's `TEST_SCOPE_SKIP`
equivalent). Route repeat verifications through the **cached runner**
(`test_cache.py`, SA-0MSGN5OJ4002OZKY):

```bash
python3 $(skill_path test)/scripts/run_tests.py --scope full --json                    # fresh full-suite run (populates cache)
python3 $(skill_path test)/scripts/run_tests.py --summary --suite all                   # read-only summary (shows cached scope), never executes
python3 $(skill_path test)/scripts/run_tests.py --scope full --strict-git-env --force --json   # final release gate (manual)
```

The release gate runs with ``--strict-git-env`` (SA-0MUIULX49001BWGG): it
refuses to start (exit 2) when a repository-override variable such as
``GIT_DIR`` is present in the environment, because a leaked value can redirect
real-git test fixtures at the live checkout. The pre-push hook applies the same
``--strict-git-env`` flag for ``dev``/``main`` pushes. A **worktree-managed**
``GIT_DIR`` (``<main>/.git/worktrees/<name>``, which git exports to hooks run
from a linked worktree) is exempt — it is git's own hook environment, not a
leak (SA-0MUMR3QPM002VK7M). An operator can override any genuine detection
with ``RUN_TESTS_ALLOW_REPO_OVERRIDES=1`` (loud warning; not recommended) — the
scrub is still applied either way.

The run and final-gate commands use ``--scope full`` explicitly: the release
gate must be backed by **full-suite** evidence. A ``changed``-scope (partial)
cached result is never sufficient for a release — and ``--summary`` reports
the cached scope so a partial summary is not mistaken for full-suite
verification — see scope-aware test execution
([test-skill reference](../../docs/dev/test-skill-reference.md)).

**The full-suite gate does not type-check.** Every test runner in the
framework (vitest, `node --test`, pytest) transpiles or interprets without
type-checking, so a TypeScript tree that does not compile can still be full
suite green. The release therefore also runs a **fatal build/type-check gate**
(`scripts/release/assert-build.mjs`) on the merged tree: it runs the
repository's build (`package.json` `scripts.build`) and blocks the release on
failure (SA-0MWKQ5TXL005CLX5). It is a no-op without a `scripts.build`, so
repos without a build are unaffected; `SHIP_BUILD_SKIP=1` bypasses it (logged;
not recommended). The gate is only as strong as the build script itself: a
`build`/`typecheck` command must cover the **whole** source tree, package
subtrees included. A root `tsc` whose `include` is `["src/**/*"]` does **not**
cover `packages/*` — that is a **project-side configuration error**, not an
accepted release state. See
[release-process.md — Build / Type-Check Gate](../../docs/dev/release-process.md#build--type-check-gate).

Cached results are valid for the same git state within the 2-hour TTL; a changed tree, expired TTL, or corrupt entry always triggers a fresh run. See [`docs/dev/release-tests.md`](../../docs/dev/release-tests.md).

## Preferred execution behaviour (policy)

- Always invoke `$(skill_path ship)/scripts/run-release.js` for dev→main merges; do NOT substitute ad-hoc git commands.
- Manual fallback only in narrow edge cases: script missing, fails with operator-okayed fallback, or human explicitly requests manual steps.
- Script unavailable → refuse automatic release and direct operator to `docs/dev/release-process.md`.

## Preconditions & safety

- Never force-push or rewrite history on `main` or `dev`; never bypass required status checks unless `--force` is explicitly instructed.
- Always log merge audit via `wl comment add`; never push directly to `main` — all merges go through a PR satisfying branch protection.

## Integration with AGENTS.md

The implement workflow uses `pushToDev()` internally; the ship `release` action promotes `dev` to `main`. See [AGENTS.md](../../AGENTS.md) and [[concepts/git-worktree-best-practices-for-agent-workflows]].

When inspecting release artefacts (logs, manifests, thresholds), follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

## Outputs

GitHub PR `release/dev-to-main-<timestamp>` → `main`; worklog audit comment (merge hash + PR URL); operator notification summarising the merge.


## Final step: standardized end-of-session report

Render the canonical end-of-session report (helper: [`../report/SKILL.md`](../report/SKILL.md)) as the **last step**, replacing any ad-hoc end-of-session summary:

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> \
  --skill-name ship \
  --headline "<1-3 sentence headline summary>" \
  --ac "Pre-release gates passed | release script output | met" \
  --ac "Dev-to-main merge performed | git log | met" \
  --ac "Audit comment posted and operator notified | wl comment | met" \
  --ac "CHANGELOG updated | release notes | met" \
  [--producer-actions "<producer actions needed to complete the CURRENT stage; blocking only — omit for 'None needed'>"] \
  [--notes "<freeform context/caveats/assumptions>"] \
  [--next-action <review|plan|implement|...>]
```

> **Note:** ACs record the *skill session's* own deliverables — not the work item's feature
> acceptance criteria (surfaced in the Use Cases section). Passing feature ACs would render
> the session as "Not ready to ship" even though it completed successfully.

The script prints the rendered report to stdout — **paste it verbatim into
your final response**, so the operator sees the report itself (not just the
tool call), then close with: `<work-item-id>: <one-line summary>`. Do NOT
re-summarize the report in a different format — the report is the summary. When the session ends in a terminal state with no open questions for the operator, end your final response with `</end_session>` on its own line as the very last line after the summary; if the session ends with questions for the operator, do not emit the marker.
