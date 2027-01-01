---
name: ship
description: "Canonical dev-to-main release workflow with automated gating. Use when: '/skill:ship release'."
---

# Ship Skill

Canonical agent-side dev-to-main release execution with automated gating.

## Purpose

Provide a single, deterministic release workflow: `dev` is promoted to `main`
via a gated, PR-based merge. Full implementation reference:
[docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md).

## When To Use

Execute a release (promote `dev` to `main`). Triggers: "ship it", "shipit",
"ship", "release", "promote dev", "merge dev to main", "release the changes" —
all map to `release`.

> **No work item is required for a release.** Running `/skill:ship release`
> is a work-item-exempt maintenance action: invoke it directly and do **not**
> create a release work item (nor ask the operator to create one). This is
> distinct from the automatic **closure** of `in_review`/`completed` work items
> after a verified release (Release Process step 11,
> `closeWorkItemsAfterRelease`) — that closure happens with no release work
> item existing.

Invoke with:

```
/skill:ship release
```

## Prerequisites

**Node.js** 18+, **git**, **gh** CLI, **wl** CLI, **jq** CLI.

## Internal Scripts and Modules

All scripts are internal implementation details — the only user-facing action
is `release`. Full inventory:
[docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md#internal-scripts-and-modules).
Key entry points: `run-release.js` (wrapper + gating + verified tail),
`release/merge-dev-to-main.sh` (canonical merge), `ship.js` (`pushToDev`),
`release/worklog-ref-gate.sh`, `check-audit-gate.js`,
`check-final-validation.js`, `discord-notify.js`, `release/bump-*.js`,
`release/preflight-summary.js`.

> **Path resolution:** every `$(skill_path ship)/scripts/...` reference is
> resolved at runtime by the **`skill_path` shell shim** (`~/.pi/agent/bin/
> skill_path`), which expands to the absolute skill directory from any CWD. Never
> use `./scripts/...` or `../` relative paths.

## Usage

```bash
# Execute a release (dev → main merge)
node $(skill_path ship)/scripts/run-release.js

# Usage and exit (no gates, merge or side effects)
node $(skill_path ship)/scripts/run-release.js --help

# Refresh in_review audits then exit (no merge, no Code Freeze)
node $(skill_path ship)/scripts/run-release.js --refresh-audits

# Pre-release dry run: traverse every gate (incl. doc gate) read-only and print verdicts
node $(skill_path ship)/scripts/run-release.js --dry-run --bump <patch|minor|major>

# Pre-Code-Freeze doc-gate author-path self-check (read-only)
node $(skill_path ship)/scripts/release/doc-gate.js --self-check --json

# Recovery: finish an already-landed release's post-release tail
node $(skill_path ship)/scripts/run-release.js --finish-release <version>

# Operator override: explicit bump, skipping the bump evaluation
node $(skill_path ship)/scripts/run-release.js --bump minor

# Emergency-only: bypass the documentation gate (loud warning, no other gate skipped)
node $(skill_path ship)/scripts/run-release.js --skip-doc-review
```

### `--bump` and the version bump evaluation

`--bump patch|minor|major` is an operator **override**: it skips the [version
bump evaluation](#version-bump-evaluation) and is forwarded unchanged to
`release/merge-dev-to-main.sh` (whose own default remains `patch`). Without an
explicit flag the agent evaluates the release and chooses the bump — patch
automatically, minor/major only after producer approval in the session.

### Fail-fast argument handling

The wrapper validates its arguments **before** the Code Freeze marker,
project-root resolution and every gate. `--help`/`-h` print usage and exit **0**
without invoking any gate, merge script, `wl`, git mutation, notification or
close command. An unrecognised flag (or a value-taking flag with a missing
value) exits **13** with usage and runs nothing; unknown flags are **never**
forwarded to the merge script. This protects against the 2026-10-09 incident
where `--help` reached the merge script and the tail closed 98 items against an
already-shipped tag (see the
[newly-created-tag gate](#newly-created-tag-gate-exit-14)).

### Pre-flight audit refresh (`--refresh-audits`)

```bash
node $(skill_path ship)/scripts/run-release.js --refresh-audits [--dry-run]
```

Refreshes `in_review` items (children included) with the same bounded
remediation, then exits **without merging or setting the Code Freeze marker**.
Exit 0 when nothing remains; 12 when items still need attention. `--dry-run`
reports the plan without invoking the runner. Run the [pre-release preflight
summary](#pre-release-preflight-summary) first to size the backlog: the refresh
is bounded, so a large backlog is drained outside the release per
[pre-release remediation](#pre-release-remediation).

**Backlog-aware short-circuit.** When the refresh backlog (items needing a
re-audit: missing/stale/transient) exceeds
`SHIP_AUDIT_REFRESH_BACKLOG_THRESHOLD` (default 5, the bounded remediation
budget's item cap `SHIP_AUDIT_REMEDIATION_MAX_ITEMS`), the refresh **exits
without spending any budget** and prints a remediation plan instead: counts by
missing/stale/transient and genuine failing verdicts, the estimated per-item and
total effort (the per-item audit timeout per item), and the serial drain
(`audit_runner.py issue <id> --strict` / `batch --strict`) and pre-release
remediation commands. Exit code is still **12** — a short-circuited backlog is
never reported as cleared. A backlog within the threshold refreshes as before;
`--dry-run` still invokes no runner and also notes whether a real run would
short-circuit.

### Narrow audit bypass (`--skip-audit-remediation`)

Skips only the **in-gate** audit re-audit attempts. Every in-scope item must
still have a passing audit (`readyToClose === true`), so a missing/stale/failing
audit still blocks. It does **not** bypass the unmerged-branches,
critical-items, worklog-refs, producer-review or final-validation gates, and is
not forwarded to the merge script. Typical use: `--refresh-audits` first, then
`--skip-audit-remediation` so no gate spawns an audit.

### Documentation gate (exit 15) and `--skip-doc-review`

After the final-validation sweep and before the merge, the documentation gate
(`release/doc-gate.js`) validates each release candidate item (`getCandidateItems()`) against the doc-review skill's completeness stage: its shipped
capability must have a documentation entry reachable from `README.md`.
A candidate item can declare that entry explicitly with a `## Documentation`
section in its description — one repo-relative path per list item with an
optional `#anchor` (e.g. `- docs/BOT_FRAMEWORK.md#the-bot`). A declaration is
validated against the link graph (reachable within two hops, anchor exists when
given) and is authoritative: an empty or invalid declaration blocks even when
incidental prose matches a tooling capability name. This is the documented path
for gameplay items, whose `src/**` surface the tooling-only capability inventory
cannot represent. Without a `## Documentation` section the existing capability
matching applies. A
`missing` or `partial` verdict blocks with **exit 15** and suppresses the merge
and the whole post-release tail; obviously exempt items (chore/dependency
bumps, pure internal refactors) are recorded `not-applicable` with a reason,
never silently skipped. Blocking gaps feed the doc-review editing pass, which
runs the doc-review skill in release mode: it records its work on **one
release-scoped doc-review work item** (filed idempotently via the shared
identity-aware filing helper, `--issue-type task`, per project/scope so a
repeated pass reuses the item with an occurrence comment; the release itself
stays work-item-exempt), rewrites the documentation, commits it and pushes that
commit fast-forward to `dev` (never force, never `main`) so the release merge
captures it; re-validation must still find any remaining gap or the gate exits
15. The gate runs inside the Code Freeze window
and the marker is cleared on both success and exit 15.

`--skip-doc-review` is an **emergency-only** escape: it skips this gate only
(and the editing pass), logs a loud warning, and is stripped before the merge
script argv. Every other gate, the merge and the tail still run.

### Partial-release recovery (`--finish-release <version>`)

```bash
node $(skill_path ship)/scripts/run-release.js --finish-release <version>
```

A release can land on `main` (merge, PR and tag pushed) while its post-release
tail never ran, leaving shipped items at `completed/in_review` and the
announcement unsent. Re-running the normal release cannot fix this — the tag
already exists, so the
[newly-created-tag gate](#newly-created-tag-gate-exit-14) refuses with exit
**14**. This runs **only the verified post-release tail** (verify merge →
notification → close → cleanup → sync `dev` last) via
`runVerifiedPostReleaseTail()`, with **no merge, no PR, no tag creation, no
version bump and no Code Freeze marker**, exiting **before** any gating check.
Provenance comes from `verifyReleaseMerge()` (tag on `origin` and an ancestor of
`origin/main`), and the tail is told `{ tagCreatedByThisRun: true }`; the
notifier stays fail-closed, so only a *verified* release is announced.
Re-running is idempotent for closure (items carrying `Shipped in v<version>`
are skipped); a re-run re-announces (documented, accepted). Exit codes: **0**
tail completed; **11** merge verification failed; **13** invalid argument.

### Programmatic access

```javascript
import { pushToDev } from '<skill-path>/scripts/ship.js';
import { makeBranchName, validateBranchName, isBranchBlocked } from '<skill-path>/scripts/git-helpers.js';
const result = pushToDev('origin');
if (!result.success) { /* handle failure, e.g. create a merge-conflict work item */ }
makeBranchName('SA-001', 'fix-login-bug');     // → 'wl-SA-001-fix-login-bug'
isBranchBlocked('main');                       // → true
```

`<skill-path>` is `$(skill_path ship)` resolved via the tool.

## Pre-release preflight summary

**Agent step — before any gate and any git mutation, alongside the [version
bump evaluation](#version-bump-evaluation).** Run the read-only preflight
summary:

```bash
node $(skill_path ship)/scripts/release/preflight-summary.js          # human-readable
node $(skill_path ship)/scripts/release/preflight-summary.js --json   # structured
```

It renders one summary combining the version bump review packet with release
readiness: the number of `stage: in_review` release candidates, how many have
a current passing audit, how many still need an audit
(missing/stale/transient), how many carry a genuine failing verdict, and how
many top-level candidates have **not yet been producer reviewed**
(`needsProducerReview` true/unknown). **Present this summary to the producer
before starting the full release process — together with the proposed
`patch`/`minor`/`major` bump.** The preflight is read-only, performs no
judgement and never blocks (exit 0 always; unreadable sources warn and are
reported as unavailable). If the summary shows outstanding audits, failing
verdicts or producer-review holds, complete [pre-release
remediation](#pre-release-remediation) before invoking `run-release.js`.

## Pre-release remediation

A release after a busy cycle usually needs remediation before the gates can
pass: audits may reject many items (`Ready to close: No` demotes an item to
`open`/`plan_complete`, priority `critical`, `needsProducerReview=true`), and a
large audit backlog cannot be drained inside the release gate's bounded
remediation budget (`--refresh-audits` is bounded). Complete remediation
**outside** the release so the gates only verify:

- **Drain audits serially** — re-audit missing/stale items one at a time,
  children before parents (parent epics reuse fresh child verdicts); run long
  drains in the background via [background job
  etiquette](../shared/background-job-etiquette.md) (`wait_for_job.py`). Service
  pending in-main-slot child screens and persist their verdicts before
  re-auditing the parent. Use `--ship-triggered` for verification re-audits of
  unchanged work so a passing audit does not re-arm the producer-review flag.
- **Batch the rework without per-item tests** — fix the rejected items first
  and defer test execution to one full suite at the end: land code changes via
  the implement merge queue (`IMPLEMENT_MERGE_QUEUE=1 implement.py finish <id>`
  per item, then one `merge_queue.py drain` that runs a single full-suite gate
  on the merged batch). Worklog-only remediation (reworded ACs, Key Files,
  evidence comments, child screens) needs no commit and no test run; builds
  still run per change. Verify once with the full suite after the batch, then
  re-audit each item.
- **Keep producer review explicit** — remediation is new work. The audit
  runner's producer-review freshness signal covers implementation work too
  (SA-0MY1K57NU003F1X3): a prior passing audit records an implementation
  evidence fingerprint (commits attributable to the item, the paths they
  touch, Key Files) beside the content fingerprint, so a remediation commit
  landed after a producer review re-arms `needsProducerReview` (or is
  reported by `preflight-summary.js`) even when title/description are
  unchanged. Ambiguous/legacy prior audits fail safe to flagged. Do not
  assume an earlier producer review still applies: unless the producer has
  explicitly delegated clearing a named batch **in this session**, set/keep
  `needsProducerReview=true` on changed items and report them. When the
  producer delegates ("clear the holds whose audit is fresh and ready to
  close"), clear only items whose audit is fresh AND `readyToClose: true`,
  record the basis in a comment, and list every cleared hold in the summary.
- **Re-run the preflight and a dry run** — remediation changes the candidate
  set: re-run `preflight-summary.js`, re-check the bump decision (especially if
  new items were created), and run `run-release.js --dry-run --bump
  <approved>` to validate the full gate ordering before the real release; record
  the verdict report as a comment on the relevant work item (see
  [Pre-release dry-run check](#pre-release-dry-run-check)).

## Pre-release dry-run check

**Agent step — after remediation and before the real release starts (before
Code Freeze).** Run the read-only dry run:

```bash
node $(skill_path ship)/scripts/run-release.js --dry-run --bump <approved>
```

It traverses the **full gate ordering** — unmerged branches, audit readiness,
critical items, worklog refs, producer review, final validation, the
documentation gate and the doc-gate author-path self-check — **without
short-circuiting**, then prints an ordered verdict report (`PASS`/`FAIL` per
gate, per-item documentation verdicts and the blocking reasons) ending in a
single `Pre-release dry-run verdict: PASS|FAIL` line. The exit code is the first
failing gate's code (or 0 when every gate passes).

A dry run is **strictly non-mutating**: in-gate audit remediation and the
doc-review authoring pass are skipped, and an existing `--dry-run` merge-script
invocation performs no fetch, branch, checkout, merge commit, tag, push or PR.
The live worklog, the main checkout and branches are left untouched, so no
scratch clone is needed (a scratch clone remains an acceptable equivalent).
The Code Freeze marker is still set and cleared on every exit path, and the
stub probes (documentation self-check/producer review) all use read-only `wl`
queries.

**Record the verdicts.** Post the dry-run report as a comment/report on the
relevant work item (the release epic or release work item), e.g.

```bash
wl comment add <work-item-id> --comment "$(cat /tmp/pre-release-dry-run.txt)"
```

Do not start the real release until the dry-run verdict is `PASS`; fix any
`FAIL` gate first (and re-run the dry run).

### Doc-gate author-path self-check

The doc-gate author path (`wl create` argv, author-model JSON parsing/config,
and the main-checkout commit/push permissions) is validated **before Code
Freeze** by the read-only self-check (also included as a dry-run verdict):

```bash
node $(skill_path ship)/scripts/release/doc-gate.js --self-check          # human-readable
node $(skill_path ship)/scripts/release/doc-gate.js --self-check --json   # structured
```

It checks: work-item filing invokes the shared `finding_filing.py` helper CLI
with `--code`/`--file`/`--title` flags (never a bare `wl create` or a positional
title) and the installed helper's `--help` advertises those flags; the production doc-review
author payload parser accepts plain, markdown-fenced and prose-wrapped JSON and
the resolved author model/timeout/base URL are valid; the checkout is a git
work tree on `dev`, git identity is configured, and a non-mutating
`git push --dry-run origin HEAD:refs/heads/dev` succeeds. Exit 0 when every
check passes, 1 when any fails.

## Version bump evaluation

**Agent step 0 — before any gate and any git mutation.** Judge the release from
the shipped items' content and choose exactly one bump: `patch`, `minor` or
`major`. `patch` proceeds automatically; `minor`/`major` is applied only after
the producer approves it **in this PI session**.

```bash
node $(skill_path ship)/scripts/release/bump-preflight.js          # human-readable
node $(skill_path ship)/scripts/release/bump-preflight.js --json   # structured
```

The preflight lists every `stage: in_review` candidate (id, title, type,
priority, `## Impact`/user story, description excerpt), the current version and
the exact bump outcomes — gather/render only, no judgement or mutation. An
empty/unreadable set reports `patch` with a warning and never blocks.

Judge content-based — from the items' **content** (`## Impact`, user story,
description) — and never from `issueType`, a label or a mechanical classifier:

| Bump | When the release… | Typical evidence |
| --- | --- | --- |
| `patch` | only fixes, documents or maintains existing behaviour | bug fixes, docs, refactors, dependency/tooling chores |
| `minor` | adds meaningful new capability without breaking existing behaviour | a new user-facing feature, command, flag, API or workflow step |
| `major` | breaks, removes or incompatibly changes existing capability | removed/renamed command or flag, changed default behaviour, breaking API or file-format change |

A `minor` needs at least one item whose Impact describes capability a user can
newly do or see; a `major` needs evidence of incompatible change. When torn
between patch and minor, propose minor — the producer can decline.

- **Patch** → no producer interaction; run the release normally.
- **Minor/major** → print the justification (each contributing item's id, title
  and why; the proposed `old → new` version; the evidence), then **ask the
  producer in this session** and wait. Until the answer arrives, apply **no** git mutation:
  no merge, tag, PR, worklog close or `run-release.js` invocation.
  **Approved** → `run-release.js --bump <approved>`. **Declined** →
  record the decision and the producer's preferred bump in the session output
  and a `wl comment add` (when a release item exists), then release with the
  preferred bump. **No producer available (headless)** → never self-approve;
  record the justification, set `needsProducerReview` on the release's work
  item (or comment and stop), and **stop** without mutation.

The pure rules (`shouldAskProducer`, `buildJustification`, `resolveApproval`)
live in `release/bump-decision.js`. An explicit `--bump <type>` overrides the
evaluation; `--skip-checks` bypasses only the branch/critical gates — it does
not bypass the evaluation or its approval gate; `--refresh-audits` exits
before any bump.

## Gating

The `release` action runs seven gating checks before merging `dev` to `main`.
Every gate audit is **strict** (`--strict`); a permissive pass never satisfies it.
Detail: [docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md).

1. **Unmerged branches** — pending feature branches abort; exit 3.
2. **Audit readiness** — top-level `in_review` items (`parentId == null`) must
   pass audits; exit 6. Missing/stale/transient audits are auto-remediated
   (`audit_runner.py issue <id>` then re-check; each `issue` remediation is a
   single-item audit and never drains the shared queue — use
   `audit_runner.py batch` for a backlog refresh); genuine verdicts block
   immediately. Bounded by `SHIP_AUDIT_REMEDIATION_TIMEOUT_MS` (29 min, clamped),
   `SHIP_AUDIT_REMEDIATION_BUDGET_MS` (30 min), `SHIP_AUDIT_REMEDIATION_MAX_ITEMS`
   (5); exhaustion blocks with `audit_runner.py batch`. A time-stale item is
   probed read-only (`audit_runner.py check-freshness <id> --json`):
   content-unchanged is fresh; only content-changed/legacy audits block, with
   the `audit_runner.py issue <id> --force` remedy.
3. **Critical items** — non-terminal critical items abort; exit 7.
4. **Worklog refs** — genuine *dangerous* refs abort; exit 8. `wl sync`
   bookkeeping refs (`refs/worklog/{data,fetched-check,tmp-reauthor}`, any ref
   holding `.worklog/worklog-data.jsonl`) and `refs/worklog/remotes/**` never
   block.
5. **Producer review** — top-level items needing producer review abort; exit 9.
   Children never block.
6. **Final validation sweep** — exit 12. Covers child scope first: a child is
   **covered** (skipped) when its nearest `in_review` ancestor has a passing
   audit, **excluded** when the parent is deleted/not `in_review`; otherwise
   uncovered children and top-level items block on a missing/stale/failing audit
   or `needsProducerReview === true` after remediation. An uncovered
   `needsProducerReview=true` child **escalates** to its nearest `in_review`
   ancestor (which blocks), a covered one is a planned override cleared by the
   close step (step 11) — never authorised by status alone. `--dry-run` reports
   without mutating (and in-gate audit remediation is skipped in dry-run).
7. **Documentation gate** — exit 15. Per-item documentation validation +
   doc-review editing pass over the release candidate set; a surviving
   `missing`/`partial` verdict blocks before the merge and the tail never runs.
   Under `--dry-run` the gate runs read-only (assessment + author-path
   self-check only, no editing pass/commit/push) and its verdicts appear in the
   dry-run report. `--skip-doc-review` is an emergency-only bypass of this gate
   alone.

All gates bypass with `--skip-checks`. CI is optional: PR checks must pass if
present; none → merge proceeds.

### Code Freeze

While a release runs, the ship skill sets a **Code Freeze marker** at
`.worklog/code-freeze.json`, written **before** gating and cleared on **every**
exit path (success, failure, abort, `--dry-run`, gating failures) via
`try/finally` + an `EXIT` trap. While present, the implement skill refuses to
start new implementation (fail-open: missing/corrupt marker never blocks).
Delete the file to clear a stale marker. Schema:
[docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md).

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success (release or `--finish-release` tail) |
| 1 | General error, incl. a release script with no exit status; fails closed with the timeout recovery |
| 2 | Missing release script |
| 3 | Unmerged branches |
| 4 | PR merge failed |
| 5 | Reserved — never emitted (`dev`-sync failure is non-fatal; recovery `git push origin dev`) |
| 6 | Audit gate failure (top-level `in_review` lack a passing audit after auto-remediation) |
| 7 | Critical-items gate failure |
| 8 | Worklog-ref gate failure |
| 9 | Producer-review gate failure |
| 10 | Release script timed out (default 3 600 s, `SHIP_RELEASE_TIMEOUT_MS`); restores the start branch, deletes/names the orphan release branch |
| 11 | Release merge verification failed; also the `--finish-release` failure exit |
| 12 | Final-validation gate failure (top-level/uncovered-child audit or producer-review) |
| 13 | Invalid argument — usage printed, nothing executed |
| 14 | No newly-created release tag (pre-existed or snapshot unreadable); all post-release steps refused |
| 15 | Documentation gate failure — a release item has missing/partial documentation reachable from `README.md` after the doc-review editing pass (also the doc-review failure/unreachable-author-model exit) |

**Missing-script fail-fast:** `run-release.js` resolves the canonical release
script **before** gating; when none exists it exits 2 immediately and runs no
git or live-`wl` gate commands.

### Newly-created-tag gate (exit 14)

Before the merge script runs, the wrapper snapshots the existing tags
(`snapshotReleaseTags()`). After the merge, the released version (from
`git describe --tags --abbrev=0`) is trusted **only** when its tag was absent
from that snapshot; otherwise the wrapper exits **14** and runs no post-release
step. An unreadable snapshot also fails closed with exit 14. This is strictly
additional to `verifyReleaseMerge` (exit 11): both checks must hold before any
item is closed.

## Release Process

```bash
node $(skill_path ship)/scripts/run-release.js
```

**Agent step, before the script runs — pre-release preflight summary and version bump evaluation.** After any `--refresh-audits` pre-flight and *before* invoking the release script, the agent runs the read-only preflight (`release/preflight-summary.js`) to present the readiness counts (audits needed, genuine failing verdicts, top-level items not yet producer reviewed) alongside the bump decision, then judges the release from the shipped items'
content and settles the bump: `patch` proceeds automatically, `minor`/`major`
need in-session producer approval (see
[Pre-release preflight summary](#pre-release-preflight-summary) and
[Version bump evaluation](#version-bump-evaluation)). Then run the read-only
[pre-release dry-run check](#pre-release-dry-run-check) and record its verdict
report as a comment on the relevant work item before Code Freeze. An explicit
`--bump` overrides the bump choice. No git mutation happens before the choice
is settled.

0. **Locate the release script (fail-fast)** — resolves the canonical script
   before gating; exits 2 immediately if absent.
1. **Unmerged branches check** — abort if branches pending; `--skip-checks` bypasses.
2. **Pre-flight checks** — verify `gh`, `wl`, clean worktree.
3. **Critical-priority items** — exit 7 if non-terminal critical items exist.
4. **Final validation sweep** — exit 12 (see Gating check 6).
4b. **Documentation gate** — exit 15: per-item documentation validation feeds
   the doc-review editing pass, which records its work on one release-scoped
   doc-review work item (the release itself stays work-item-exempt) and pushes
   its docs commit to `dev` before the merge; a surviving `missing`/`partial`
   verdict blocks before the merge and the post-release tail never runs.
   `--skip-doc-review` skips only this gate with a loud emergency-only warning.
5. **Merge commit** — fetch dev/main, `--no-ff` merge, then regenerate derived
   files: when `scripts.build` exists, build the merged tree and commit the
   regenerated *tracked* files (`git add -u`; submodule pointers/pins restored).
   Non-fatal, real releases only. **Fatal build/type-check gate**
   (`assert-build.mjs`) blocks on a build failure before the tag (no-op without
   `scripts.build`; `SHIP_BUILD_SKIP=1` bypasses, logged) — test runners do not
   type-check.
6. **PR creation** — push `release/dev-to-main-<timestamp>`, create PR to
   `main`.
7. **Wait & merge** — if PR checks exist, wait (default 10 min)
   completion-aware via the shared [background job
   etiquette](../shared/background-job-etiquette.md) (`wait_for_job.py`, not a
   fixed `sleep N`), then `gh pr merge --merge --delete-branch`; no checks →
   merge; `--force` skips the wait.
8. **Audit logging** — merge hash + PR URL in the worklog.
9. **Verify merge** — `verifyReleaseMerge(version)`: tag on `origin` and an
   ancestor of `origin/main`, else exit 11, no items closed; the
   [newly-created-tag gate](#newly-created-tag-gate-exit-14) additionally
   requires it absent from the pre-run snapshot, else exit 14.
10. **Discord notification (non-blocking)** — posts version, tag, date, PR URL,
    CTA and changelog only after verification; a provenance guard refuses when
    the tag pre-existed; failure warns, exit unchanged.
11. **Close work items (non-blocking)** — closes `in_review`/`completed` items
    with `needsProducerReview === false`; an audit-ready parent overrides a
    flagged child (audit-authorised, never status alone). A passing-audit
    candidate whose subtree holds non-terminal descendants is cascade-closed.
    Every close is re-read (`status: completed` + `stage: done`); a lost-update
    close is retried once then reported in `unclosedCount`. Version-exact
    `Shipped in v<version>` markers skip re-closure. `--dry-run` mutates
    nothing.
12. **Branch cleanup (non-blocking)** — prunes merged local/stale remote
    branches.
13. **Sync dev with main (LAST, non-fatal)** — `syncDevWithMain()`: fetch,
    checkout `dev` deterministically (`git checkout dev` when the local branch
    exists, else `git checkout -b dev --track origin/dev` — a missing local
    `dev` is recreated unambiguously even when a second remote advertises
    `dev`, SA-0MX9P7BTP005IHM6), merge `origin/main`, push; runs after the
    verified tail so network failure can never suppress
    notification/closure/cleanup (loud warning + `git push origin dev`,
    exit 0). Exit 5 reserved. Runs from the main checkout, not worktrees.
    Transport-class failures retry with exponential backoff (3 attempts);
    deterministic failures abort on the first attempt.

Steps 9-13 are the shared `runVerifiedPostReleaseTail({ version, prUrl,
projectRoot, dryRun })` helper, reused verbatim by `--finish-release`.

### Version source convention

The release bumps the repository's version by convention: root `package.json`
when it declares a version, else `pyproject.toml`'s `[project].version` — so a
Python-only repo releases through the same pipeline. `release/bump-version.js`
rewrites only the matching value (line-based and `[project]`-scoped; `--dry-run`
writes nothing), and `merge-dev-to-main.sh` stages that file (`VERSION_FILE`),
keeping the bumped version on a dev-merge conflict. Unsupported layouts fail
with a combined message naming both candidate files.

### Discord release notification

After a successful, verified release the ship skill posts release details +
changelog to a Discord channel. The webhook URL is read from
`discord.webhook_url`, precedence **private → project → global**:

```yaml
# precedence: <project>/.worklog/config.private.yaml (gitignored secret, preferred)
#          → <project>/.worklog/config.yaml (tracked, non-secret)
#          → ~/.pi/agent/config.yaml (global fallback)
discord:
  webhook_url: https://discord.com/api/webhooks/<id>/<token>
```

The first file defining `discord.webhook_url` wins; neither → skipped with an
info log and the release completes normally. `projectName`, `projectDescription`
and the call-to-action (`cta`) use the **same** precedence. When unset, the
pitch is generated from the leading `README.md` prose via the shared LLM
caller, and the CTA is omitted; either failing never fails the release. The
composed embed is pitch → release focus (from the `> **Release focus:** …`
marker) → `**<projectName> v<version>**` line → CTA → changelog, truncated to
≤ 4096 chars. The webhook is
a **secret** — never commit it; prefer the gitignored private file (template at
`.worklog/config.private.yaml.example`). A failed/slow POST logs a warning and
never changes the exit code. Detail:
[docs/dev/ship-skill-reference.md](../../docs/dev/ship-skill-reference.md).

### Test isolation (mandatory)

Close-work-items unit tests must **never mutate the live worklog** — inject
`getCandidateItemsFn`/`runCloseCommand`/`getCommentsFn`/`getCloseStateFn` fakes,
never the live `wl` defaults; the post-close and idempotency boundaries must
also be injected.

### Remediation sweep: test-spuriously-closed work items

If the test-isolation bug recurs (items closed "Shipped in v1.0.0"/"v1.2.3"
that never shipped), run from the main checkout:
`node $(skill_path ship)/scripts/remediate-spurious-closes.js` — deletes close
comments authored by `worklog` with exactly those reasons and restores each item
to `status=completed, stage=in_review`. Legitimate close comments are never
touched; re-running is a no-op.

### LLM caller configuration

Release-time text generation (Discord pitch and release focus) uses the shared
provider-configurable caller `scripts/llm.js`. Precedence per axis: **explicit
opts > environment > DeepSeek default** — `LLM_BASE_URL`, `LLM_MODEL`,
`LLM_API_KEY_ENV`, `LLM_TIMEOUT_MS` (default 30000). To use the local proxy's
keyless `author` model:

```bash
LLM_BASE_URL=http://localhost:8000/v1 LLM_MODEL=author /skill:ship release
```

The base URL is normalised so `/v1` joins without duplicating the segment. A
custom endpoint is keyless-capable: `Authorization: Bearer …` is sent only when
a key is resolved (set `LLM_API_KEY`), so a stale `DEEPSEEK_API_KEY` never
reaches the proxy. Any failure returns `null` and never blocks the release.

## Fallback: Human Release Manager

For repos where the automated merge is unsuitable, follow
[`docs/dev/release-process.md`](../../docs/dev/release-process.md).

| Approach | Description | When to use |
|----------|-------------|-------------|
| **Automated script** | `node $(skill_path ship)/scripts/run-release.js` manually | Script available |
| **Direct merge** | `git checkout main && git merge origin/dev --no-ff` | No branch protection on main |
| **Manual PR** | Temp branch with merge result, open a PR | Human review desired |

### Pre-merge checklist

1. No dev↔main merge conflicts. 2. No non-terminal critical items (automated;
`--skip-checks` bypasses). 3. Configured CI checks pass; no CI → satisfied.
4. `CHANGELOG.md` auto-generated by the release script.

### Full-suite gate at release time

The full suite is verified on the merged dev→main tree by
`scripts/release/merge-dev-to-main.sh`: after merging `origin/dev` and all
tree-modifying steps it runs `run_tests.py --scope full --strict-git-env` (the
[test skill](../test/SKILL.md) `/skill:test` runner) and **blocks the release**
(non-zero, before tagging/PR) when red. `SHIP_TEST_SKIP=1` bypasses (not
recommended; the pre-push hook's `TEST_SCOPE_SKIP` equivalent). Route repeat
verifications through the **cached runner** (`test_cache.py`):

```bash
python3 $(skill_path test)/scripts/run_tests.py --scope full --json                    # fresh full run (populates cache)
python3 $(skill_path test)/scripts/run_tests.py --summary --suite all                   # read-only summary, never executes
python3 $(skill_path test)/scripts/run_tests.py --scope full --strict-git-env --force --json   # final release gate (manual)
```

`--strict-git-env` refuses to start (exit 2) when a repository-override variable
such as `GIT_DIR` leaks into the environment (worktree-managed `GIT_DIR` is
exempt); `RUN_TESTS_ALLOW_REPO_OVERRIDES=1` overrides genuine detection (loud
warning). A `changed`-scope cached result is never sufficient for a release, and
`--summary` reports the cached scope.

**The full-suite gate does not type-check** (all runners transpile/interpret), so
the release also runs the fatal `assert-build.mjs` gate (step 5). A
`build`/`typecheck` command must cover the whole source tree — a root `tsc` with
`include: ["src/**/*"]` misses `packages/*` and is a project-side configuration
error. See [release-process.md — Build / Type-Check
Gate](../../docs/dev/release-process.md#build--type-check-gate). Cached results
are valid for the same git state within the 2-hour TTL; a changed tree, expired
TTL or corrupt entry triggers a fresh run. See
[`docs/dev/release-tests.md`](../../docs/dev/release-tests.md).

## Preferred execution behaviour (policy)

- Always invoke `$(skill_path ship)/scripts/run-release.js` for dev→main
  merges; do NOT substitute ad-hoc git commands. Manual fallback only when the
  script is missing, fails with operator-okayed fallback, or a human explicitly
  requests it — then direct the operator to `docs/dev/release-process.md`.

## Preconditions & safety

- Never force-push or rewrite history on `main`/`dev`; never bypass required
  status checks unless `--force` is explicitly instructed.
- Always log the merge audit via `wl comment add`; never push directly to `main`
  — all merges go through a PR satisfying branch protection.

## Integration with AGENTS.md

The implement workflow uses `pushToDev()` internally; the ship `release` action
promotes `dev` to `main`. See [AGENTS.md](../../AGENTS.md) and
[[concepts/git-worktree-best-practices-for-agent-workflows]]. When inspecting
release artefacts follow the shared [tool-output budget](../shared/tool-output-budget.md).

## Outputs

GitHub PR `release/dev-to-main-<timestamp>` → `main`; worklog audit comment
(merge hash + PR URL); operator notification summarising the merge.

## Final step: standardized end-of-session report

Render the canonical report from [skill
boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report);
`--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with
`<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name ship --headline "<1-3 sentence headline summary>" --ac "Pre-release gates passed | release script output | met" --ac "Dev-to-main merge performed | git log | met" --ac "Audit comment posted and operator notified | wl comment | met" --ac "CHANGELOG updated | release notes | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```
