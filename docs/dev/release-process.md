# Release Process: dev → main

This document describes the release checklist and merge workflow for promoting
tested changes from the `dev` integration branch to `main`.

## Roles

### Release Manager

The **Release Manager** is the person or role authorised to perform the
`dev` → `main` merge. The Release Manager:

- Runs the local test suite and confirms all required checks pass.
- Executes the merge script or performs the merge manually.
- Records the merge in the worklog with approval metadata.

Currently, the Release Manager role is held by the **project maintainer /
Producer**. Delegation of this role must be approved by the Producer and
recorded in this document.

## Branch Model

| Branch / Worktree | Purpose                                                                  |
|-------------------|--------------------------------------------------------------------------|
| `main`            | Always releasable; production-ready code.                                |
| `dev`             | Integration branch; agents push completed work here (from worktrees).    |
| `wl-<id>-<desc>`  | Feature branches (one per work item) inside a worktree.                  |

Agents work in worktrees with feature branches (see the [[concepts/git-worktree-best-practices-for-agent-workflows]] wiki page for the canonical workflow), push to `dev`, and the Release Manager promotes `dev` → `main` after review.

The release/ship process operates from the **main checkout** (not a worktree).
Implementation agents create worktrees for feature work; after pushing to dev,
they clean up the worktree and return to the main checkout.

## Overview

- Agents work in worktrees with feature branches and push completed work to `dev` as the integration step. See the [[concepts/git-worktree-best-practices-for-agent-workflows]] wiki page for the canonical worktree workflow.
- Tests run locally on every change (no CI pipeline; see [Release Tests](./release-tests.md)).
- A human reviewer inspects local test results and triggers the merge from `dev` → `main`.
- `main` must always be releasable.

> **No work item is required for a release.** The `/skill:ship release` action is
> work-item-exempt: do **not** create a work item for the release. The automatic
> **closure** of `in_review`/`completed` items after a verified release
> (see [Post-merge Steps](#post-merge-steps)) is a separate step that needs no
> release work item to exist.

## Pre-merge Checklist

Before merging `dev` into `main`, the Release Manager **must** verify:

1. **Test suite results**
   - Smoke tests have passed locally.
   - Critical tests have passed locally.
   - The full test suite has passed locally (see [Release Tests](./release-tests.md) for commands).
   - The repository build (`npm run build`) passes and type-checks the **full**
     source tree, package subtrees included. Tests do not type-check, so this
     is a separate requirement; the release's [Build / Type-Check
     Gate](#build--type-check-gate) enforces it on the merged tree. A build
     script whose `tsconfig`/include omits `packages/*` is a project-side
     configuration error, not an accepted state.

2. **No open merge conflicts**
   - Ensure `dev` has no unresolved conflicts with `main`.
   - Run `git diff main...dev --name-only` to inspect divergent files.

5. **Critical-priority items gate — all critical items are in terminal state**
   - The automated release script (`run-release.js`) now enforces this check
     automatically at exit code 7. No critical-priority work items should be
     in a non-terminal state (i.e., not `completed`/`in_review` or `completed`/`done`).
   - Run the gate manually to check:

     ```bash
     node skill/ship/scripts/run-release.js --dry-run
     ```

   - If the gate fails, review the blocking items and either resolve them or
     use `--skip-checks` to bypass in exceptional circumstances.

6. **Review outstanding worklog items**
   - Run `wl list --status open --priority high --json` to check for any
     high-priority items that may block the release (critical items are
     already checked automatically by the gate above).

7. **No open blockers**
   - All blocking work-items related to the release are closed.
   - No unresolved merge conflicts exist on `dev`.

8. **Audit readiness gate — all `in_review` and `completed` items have passing audits**
   - The automated release script (`run-release.js`) enforces this gate at exit code 6.
   - The gate distinguishes a genuine "not ready to close" verdict from an audit
     that merely timed out or hit a transient failure (provider error, script
     execution failure). Timed-out/transient audits are reported as warnings in
     the gate output and do **not** block the release.
   - Run the gate manually to check:

     ```bash
     node skill/ship/scripts/run-release.js --dry-run
     ```

   - If the gate fails, run `wl audit-show <blocking-item-id> --json` to inspect
     the audit status, then re-run the audit with:

     ```bash
     python3 skill/audit/scripts/audit_runner.py issue <blocking-item-id>
     ```

   - If the audit timed out because it outran the per-call 1800s Pi timeout, raise
     the effective timeout for the re-run:

     ```bash
     # Via CLI flag (per-call timeout in seconds):
     python3 skill/audit/scripts/audit_runner.py issue <blocking-item-id> --timeout 3600

     # Or via env var (applies whenever --timeout is not passed):
     AUDIT_PI_TIMEOUT=3600 python3 skill/audit/scripts/audit_runner.py issue <blocking-item-id>
     ```

   - Use `--skip-checks` to bypass the gate in exceptional circumstances.

9. **Documentation gate — every release candidate item is documented (exit 15)**
   - The automated release script (`run-release.js`) enforces this gate at exit
     code 15, after the audit readiness gate and before the merge commit: each
     release candidate item's shipped capability must have a documentation
     entry reachable from `README.md`.
   - Blocking `missing`/`partial` gaps feed the doc-review editing pass, which
     records its work on one release-scoped work item and pushes its docs
     commit to `dev` before the merge; a surviving gap aborts the release — the
     merge and the whole post-release tail never run.
   - Run the gate manually to check:

     ```bash
     node skill/ship/scripts/run-release.js --dry-run
     ```

   - `--skip-doc-review` is an **emergency-only** bypass of this gate alone;
     `--skip-checks` bypasses every gate.

10. **Producer-review gate — no items flagged for producer review**
   - The automated release script (`run-release.js`) enforces this gate at exit code 9.
   - Items with `needsProducerReview = true`, `null`, or `undefined` are blocking.
   - Run the gate manually to check:

     ```bash
     node skill/ship/scripts/run-release.js --dry-run
     ```

   - If the gate fails, review the blocking items and either resolve them
     by setting `needsProducerReview = false` or use `--skip-checks` to bypass.

11. **Verify CHANGELOG.md is up to date**
   - The release script now generates `CHANGELOG.md` automatically from
     worklog items (completed / in_review) during the release flow.
   - Verify that the generated `CHANGELOG.md` section reflects the correct
     release version and contains all expected entries.

## Local Test Jobs

The test suite is expected to run locally before any merge:

- **Smoke tests**: Quick sanity checks that core functionality works.
- **Critical tests**: Tests for high-priority features and known failure points.
- **Full test suite**: Run before the `dev` → `main` merge to catch regressions.

See [Release Tests](./release-tests.md) for commands to run these locally.

## Merge Procedure

### Option A — Automated merge script (recommended)

Run the merge script from the repository root:

```bash
bash skill/ship/scripts/release/merge-dev-to-main.sh
```

The script will:

1. Fetch the latest `dev` and `main` from origin.
2. **Automatically increment** the version in `package.json` (default: patch
   bump; use `--bump minor` or `--bump major` to override) and commit it.
3. **Generate `CHANGELOG.md`** by querying worklog for completed / in_review
   work items, categorising by issue_type, and prepending a new release
   section. The updated file is committed.
4. Merge `dev` into the release branch (`dev` → `main`).
5. **Regenerate derived version files** — when `package.json` declares a
   `build` script, run `npm run build` on the merged tree and commit the
   regenerated tracked files (non-fatal *for regeneration*; see [Derived
   Version File Regeneration](#derived-version-file-regeneration)).
6. **Build / type-check gate** — run the repository's build
   (`package.json` `scripts.build`) on the merged tree and **block the
   release** on failure (see [Build / Type-Check Gate](#build--type-check-gate)).
   A tree that does not compile is never tagged or promoted. `SHIP_BUILD_SKIP=1`
   bypasses (logged; not recommended).
7. Create an **annotated git tag** `v<new-version>` on the merge commit.
8. Push the merge branch and the tag to `origin`.
9. Create a **GitHub Pull Request** from the temp branch to `main`.
10. Wait for required status checks to pass on the PR (if any are configured).
11. Merge the PR using `gh pr merge --merge --delete-branch`.
12. Record an audit comment in the worklog with the merge commit hash,
    PR number, and approver identity.

Example with custom bump:

```bash
bash skill/ship/scripts/release/merge-dev-to-main.sh --bump minor
```

The PR-based approach works with **server-side branch protection** on `main`
that requires pull requests or status checks. The script uses the `gh` CLI to
create and merge the PR, so branch protection rules are satisfied.

### Option B — Manual merge (without branch protection)

If `main` does not have branch protection and you prefer a direct merge:

```bash
# Fetch latest
git fetch origin

# Switch to main
git checkout main
git pull origin main

# Merge dev
git merge origin/dev --no-ff -m "Release: merge dev into main (manual)"

# Push main
git push origin main
```

Then manually record the audit in the worklog with the merge commit hash
and CI run details.

### Option C — Manual PR (for review)

If you want human review of the merge before it lands:

```bash
# Create a temp branch with the merge result
git fetch origin
git checkout origin/main -b release/dev-to-manual-$(date +%Y%m%d%H%M%S)
git merge origin/dev --no-ff -m "Release: merge dev into main"
git push origin HEAD

# Create the PR manually
gh pr create --base main --head "$(git rev-parse --abbrev-ref HEAD)" --title "Release: merge dev into main"
```

## Post-merge Steps

1. Verify `main` is healthy — run the local test suite against the merge
   commit before deploying.
2. **Verify the release merge landed (gating)** — before any work item is
   closed, the release pipeline verifies the dev→main merge actually happened:
   the released version tag `v<version>` must exist on `origin` and the tag
   commit must be an ancestor of `origin/main`. If verification fails, the
   release aborts with exit code 11 and **no work items are closed**.
3. **Work items are automatically closed** — After a successful, *verified*
   release via `run-release.js`, all work items that passed the audit
   readiness gate (items in `in_review` stage or `completed` status, excluding
   `stage: done`) are closed with the reason `"Shipped in v<version>"`. Only
   items with `needsProducerReview = false` are closed — items with
   `needsProducerReview` set to `true`, `null`, or `undefined` are skipped and
   logged as "Skipped (needs producer review)". This is a non-blocking step —
   individual close failures are logged as warnings but do not affect the
   release outcome.
   - **Terminal descendants do not block the close.** `wl close --force`
     recursively sweeps a parent's descendants, so the close step refuses a
     candidate whose subtree contains work outside the candidate set (the
     scope guard, SA-0MU2OY1N9000XL2H). A passing parent audit now cascades
     its descendants to `completed`/`done` (SA-0MUR7Y3BJ004FGPP), and the
     close step additionally excludes terminal (`stage: done` / `status:
     deleted`) descendants from that collateral set (defence-in-depth,
     SA-0MUJKPDAA002VVDP). An audit-approved parent therefore closes without
     a false `--force` collateral refusal; only descendants still in a
     genuinely non-terminal state are named in a refusal.
   - **Fallback cascade for audits recorded outside the runner.** The
     audit-side cascade above only fires on the audit runner's verified
     `Ready to close: Yes` path. An audit recorded manually / via
     `wl audit-set` (which lives in the worklog CLI, outside this repository)
     bypasses it, so an audit-ready parent (`readyToClose = true`) can still
     arrive at the close step with non-terminal descendants. The close step
     now cascades those descendants itself — setting each non-terminal
     descendant to `completed`/`done` with a comment naming the authorising
     parent and audit timestamp — and then closes the parent. This is
     authorised by the passing audit verdict **only**: a candidate whose audit
     is missing or not passing is still refused over its non-terminal
     descendants, preserving the scope guard. A per-child cascade failure
     leaves that child in the collateral set, so a partially-cascaded subtree
     is refused rather than force-closed. Under `--dry-run` the planned
     cascade is reported but no mutation occurs (SA-0MUR7Y3BJ004FGPP
     recurrence).
   - **The refusal names its real cause.** A descendant held back solely
     because `needsProducerReview = true` is reported with a distinct
     `Refused: descendant(s) need producer review: …` reason (also exposed on
     `refusedItems[].needsProducerReview`) instead of being lumped under the
     generic "outside the candidate set" collateral list
     (SA-0MUJKPDAA002VVDP AC2). The parent is still refused, so the scope
     guard is unchanged; a mixed subtree reports both causes.
   - **Closes are verified, not assumed.** After each `wl close`, the item's
     persisted lifecycle is re-read via the injectable `getCloseStateFn`
     boundary (default `getItemLifecycle`); an item counts as closed only when
     `status: completed` **and** `stage: done`. A close that exits 0 but does
     not persist — the concurrent-`wl sync` lost-update race
     (WL-0MUXA5RI2009EUTJ) — is retried once and re-verified. If it is still
     not terminal (or the read throws/returns `null` — fail-safe), the item is
     listed in `unclosedCount`/`unclosedItems` by id, `success` is `false`, and
     the summary never claims blanket success. The step remains non-blocking
     (SA-0MUXA5ZNZ0019QY5).
4. Version numbering, tagging, and tag pushing are **now automated** as part
   of the merge script (`merge-dev-to-main.sh`). Before merging, the script:
   - Increments the version in `package.json` (default: patch bump).
   - Commits the version change.
   - Creates an annotated git tag `v<new-version>` on the merge commit.
   - Pushes the tag to `origin`.
   - With `--force`, verifies after merging that the release branch is an
     ancestor of `origin/main` (defense in depth, exit 1 otherwise).
5. Customise the bump type with the `--bump` flag:

   ```bash
   bash skill/ship/scripts/release/merge-dev-to-main.sh --bump minor
   ```

6. Update any downstream consumers or deployment targets.

### Test-isolation failure (2026-08-07): root cause and remediation

**Root cause.** `tests/unit/test-close-work-items-after-release.mjs` invoked the
real `closeWorkItemsAfterRelease()` export against the live worklog with
hardcoded versions (`'1.0.0'` and `'1.2.3'`). Every Node test-suite run therefore
closed all real candidate work items with the spurious reason "Shipped in
v1.0.0" / "Shipped in v1.2.3" — even though no dev→main merge occurred. 360
items were affected between 2026-07-17 and 2026-08-07 (300 with v1.0.0, 36 with
v1.2.3, 24 with both). Legitimate releases use real versions (e.g. "Shipped in
v0.1.11"); v1.0.0/v1.2.3 never existed as release tags.

**Fixes (SA-0MSJ2XMQL006CVQS).**

1. **Test isolation** — the close function now accepts injectable
   `getCandidateItemsFn`/`runCloseCommand`/`getCloseStateFn` boundaries; the
   unit tests inject fakes, so running the test suite has zero effect on the
   worklog.
2. **Merge-verification guard** — `run-release.js` Step 9 (inside
   `runVerifiedPostReleaseTail()`) calls
   `verifyReleaseMerge(version)` (tag exists on origin + tag commit is an
   ancestor of `origin/main`) before closing anything; failure aborts with exit
   code 11 and closes nothing.
3. **Defense in depth** — `merge-dev-to-main.sh` verifies post-merge (force
   path) that the release branch is an ancestor of `origin/main`.
4. **Remediation sweep** — an idempotent helper,
   `skill/ship/scripts/remediate-spurious-closes.js`, deletes the spurious
   close comments and restores each affected item to `status=completed,
   stage=in_review` (the valid status/stage pair for a release-ready item;
   the worklog rejects `open`/`in_review`). It matches strictly (author
   `worklog`, content exactly `Closed with reason: Shipped in v1.0.0` /
   `v1.2.3`) so legitimate close comments are never touched.

**Re-run the sweep** (from the main checkout, safe to re-run):

```bash
node skill/ship/scripts/remediate-spurious-closes.js
```

> **Note:** If you need to see the current version, run:
>
> ```bash
> node -p "require('./package.json').version"
> ```
>
> The initial version is set to `0.1.0`.

### Version Bump Types

| Flag | Effect | Example |
|------|--------|---------|
| `--bump patch` (default) | Increments patch version | `0.1.0` → `0.1.1` |
| `--bump minor` | Increments minor version, resets patch | `0.1.0` → `0.2.0` |
| `--bump major` | Increments major version, resets minor and patch | `0.1.0` → `1.0.0` |

### Derived Version File Regeneration

Some consumer repositories derive a CLI/runtime version from `package.json` via
a build step (e.g. ContextHub's auto-generated `src/version.ts`, written by
`scripts/generate-version.cjs` during `npm run build`, and tracked in git).
After the version bump the release flow runs the repository's build **once**, on
the final merged tree between the `dev` merge and the tag, and commits any
regenerated **tracked** files (subject `Regenerate derived version files for
v<version>`) so version-parity checks pass immediately after the release
(SA-0MV7WAUHZ009UWY2).

Trigger and constraints:

- Only runs on a **real release** (never on `--dry-run`, which prints a
  would-be regeneration line instead) and only when `package.json` declares a
  `build` script (`scripts.build`). Repos without a build script are
  unaffected.
- **Non-fatal for regeneration:** a failed or slow build logs
  `Warning: derived version file regeneration failed (continuing with release)`
  and *this step* continues — mirroring the post-bump CHANGELOG step. This
  non-fatal contract covers committing regenerated files only. A build
  **failure** is separately fatal: the [Build / Type-Check
  Gate](#build--type-check-gate) below runs the same build and blocks the
  release, so a tree that does not compile is never tagged.
- **Tracked files only:** regenerated files are staged with `git add -u`, so new
  untracked build droppings (e.g. `dist/`) are never committed. A derived file
  that is generated fresh (untracked/gitignored) is out of scope — the fix
  targets repos that already track their derived version file.
- **Submodule pointers and their pins restored:** after `git add -u`, every
  staged gitlink (index mode `160000`) is restored to its recorded commit, and
  every staged tracked file the build rewrote to record the advanced submodule
  SHA — a **pin** such as main-street's `configs/engine-pin.json` — is restored
  with it (both the index entry and the working-tree file). A build that
  advances a submodule checkout — e.g. main-street's `engine:sync` moving
  `./core` — therefore leaves neither a pointer bump nor a pin that disagrees
  with the recorded pointer. The rule is derived from the recorded/advanced SHA
  pair alone (no pin path list, no per-repo configuration; a full or
  ≥7-character abbreviated SHA matches), and a pin the release deliberately
  bumped in an earlier commit is preserved because the restore returns to
  `HEAD`. A deliberate engine advance for a release is a separate, pinned
  commit, never a side effect of regeneration (SA-0MVO274QN006GXGQ,
  SA-0MW6LOXBO0008706). The regeneration line names the restored pointer(s) and
  pin file(s), so the release log records what the build tried to change.

Implementation: `skill/ship/scripts/release/regenerate-version.js` (invoked by
`merge-dev-to-main.sh` after the dev merge, before the tag).

### Release Full-Suite Backstop

The full-suite gate in `skill/ship/scripts/release/merge-dev-to-main.sh` is the
named **true-full-suite backstop** for the per-command test cache
(SA-0MXP8JSPC001AAXQ AC4). It runs
`run_tests.py --scope full --no-cache --strict-git-env` **per release**, so
every resolved suite command executes afresh on the merged dev→main tree
(nothing is served from cache or stored). `SHIP_TEST_SKIP=1` bypasses it (not
recommended).

### Build / Type-Check Gate

The full-suite gate runs the test suite on the merged tree, but **tests do not
substitute for type-checking**: every test runner in the framework (vitest,
`node --test`, pytest) transpiles or interprets the source, so a TypeScript
tree that does not compile can still show a green suite. The release therefore
runs a separate, **fatal** build assertion on the merged tree, between the
derived-file regeneration step and the tag (alongside the full-suite gate):

- It runs the repository's build (`package.json` `scripts.build`) via
  `npm run build`. **A build failure blocks the release** (non-zero exit before
  tagging, PR creation or promotion).
- It is **independent of derived-file regeneration**, which keeps its own
  non-fatal semantics for *its* purpose (committing regenerated files). The
  assertion never relies on the regeneration step's outcome.
- **Repos without a `scripts.build` are unaffected** — the assertion is a
  documented no-op.
- **`SHIP_BUILD_SKIP=1`** bypasses it, mirroring `SHIP_TEST_SKIP`. The bypass
  is explicit, must be documented in the release record, and is logged loudly
  by the script; it is not recommended.
- A tree whose build fails is blocked **before the tag is created**, so a
  broken build never reaches `main` (the v1.0.30 incident: a merge dropped an
  export while leaving its consumers, producing 9 `TS2305`/`TS2724` errors that the green suite did not catch).

**Project-side configuration error — package subtrees.** The gate is only as
strong as the project's build script. A `build` (or `typecheck`) command must
cover the **full source tree**, including package subtrees. A root `tsc` whose
`tsconfig.json` `include` is `["src/**/*"]` does **not** cover
`packages/*/src/**`, so type errors under `packages/*` stay invisible. Point
the build/typecheck script at a project-wide `tsconfig` (or one `tsc -b` per
package) that includes every package subtree. A build that misses package
subtrees is a **project-side configuration error**, not an accepted release
state — the release gate cannot compensate for it.

Implementation: `skill/ship/scripts/release/assert-build.mjs` (invoked by
`merge-dev-to-main.sh` after regeneration, before the tag). Tests:
`tests/test_release_build_gate.py` and `tests/node/test-assert-build.mjs`.

### Tag Collision Handling

If a git tag already exists for the computed version (e.g., from a prior
manual tag), the script will fail when attempting to create the tag. In that
case:

1. Check existing tags: `git tag -l 'v*'`
2. Decide whether to bump the version manually (e.g., `--bump minor` instead
   of patch) or delete the conflicting tag.
3. Re-run the release script.

## Partial Release Recovery (`--finish-release`)

If a release **landed on `main`** (merge, PR and tag pushed) but its
post-release tail never ran — the 2026-11-26 `v0.2.0` case — do **not** re-run
the normal release. Re-running `run-release.js` cannot work: the released tag
already exists, so the newly-created-tag gate refuses the run with exit **14**
by design (SA-0MV13B5WO008CYXA). A partially-applied tail is finished with the
supported recovery command:

```bash
node $(skill_path ship)/scripts/run-release.js --finish-release <version>
# e.g. the 2026-11-26 recovery:
node $(skill_path ship)/scripts/run-release.js --finish-release 0.2.0
```

Run it from the **main checkout**, not a worktree.

### What it does

It runs **only the verified post-release tail**, through the same
`runVerifiedPostReleaseTail()` helper the normal release uses:

1. **Verify the release merge** — the tag `v<version>` exists on `origin` and
   its commit is an ancestor of `origin/main`. If this fails, the command exits
   **11** and nothing downstream runs.
2. **Discord notification** — the confirmed release is announced exactly once
   per run, with explicit `{ tagCreatedByThisRun: true }` provenance.
3. **Close work items** — `Shipped in v<version>` closure, idempotent: items
   that already carry the marker are skipped.
4. **Branch cleanup.**
5. **Sync `dev` with `main`** (last, non-fatal).

It performs **no merge, no PR, no tag creation, no version bump and no Code
Freeze marker**, and it runs **before** every gating check, so it completes the
tail even while other gates would fail.

### Exit codes

| Exit | Meaning |
|------|---------|
| 0 | The verified post-release tail completed |
| 11 | Merge verification failed — nothing notified, closed, cleaned up or synced |
| 13 | Invalid/unknown argument (including an invalid or missing version) — nothing executed |

### Caveats

- **Notification is at-most-once.** Re-running the command re-announces the
  release. This is documented and accepted (no dedupe store is added —
  explicitly out of scope), so run it once per recovery.
- **Closure is idempotent.** Re-running does not re-close or re-annotate an item
  already carrying the `Shipped in v<version>` marker.
- **Provenance is verification-based.** Unlike a normal release (which proves
  *this* run created the tag from a pre-run tag snapshot), the recovery path
  proves the release landed via `verifyReleaseMerge()` and supplies
  `{ tagCreatedByThisRun: true }` only after that verification succeeds. The
  notifier still fails closed by default, so a pre-existing tag is never
  announced on the normal path (SA-0MV0QEI3Q0063KH3).

## Rollback

If a release introduces a critical issue:

1. Revert the merge commit on `main`:

   ```sh
   git checkout main
   git revert -m 1 <merge-commit-hash>
   git push origin main
   ```

2. Create a bug work-item documenting the issue.
3. Fix the issue on a feature branch, push to `dev`, and follow the release process again.

## Troubleshooting

### Local test suite fails

- Identify the failing tests from the local test run.
- Create a work item for the failure using the triage skill.
- Notify the operator / Producer.
- Do not release until the full test suite passes locally.

### Merge conflicts between `dev` and `main`

- Resolve conflicts manually on the feature branch.
- Record conflict details and resolution steps in a comment on the owning work item.
- Push the resolved branch to `dev` after review.
- Re-run the pre-merge checklist.

### Script fails with authentication errors

- Ensure the `GH_TOKEN` environment variable is set with appropriate
  permissions (repo access, Actions read).
- Or log in via `gh auth login` before running the script.

## Audit Trail

Every merge must be recorded in the worklog with:

- The merge commit hash.
- The identity of the Release Manager who approved the merge.
- A brief summary of what was released.

The merge script automatically records this information. For manual merges,
the Release Manager is responsible for adding the audit comment.

### Override Auditing

When the `--force` flag is used to bypass a gate, the script emits a warning
in the audit log indicating that the gate was bypassed. This provides a clear
audit trail for any merges that did not satisfy all gates.
