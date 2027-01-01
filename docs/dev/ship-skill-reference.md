# Ship skill — implementation reference

Deep implementation-reference detail relocated from `skill/ship/SKILL.md`
(relocation tracked by SA-0MSLK7SAE0032V9K). The SKILL.md is the agent-facing
operational brief; this document preserves the full implementation reference
for maintainers and release operators. Workflow semantics are unchanged —
every command/flag documented here is still valid.

> **Tool output:** when this reference tells you to read or search context,
> follow the shared [tool-output budget](../../skill/shared/tool-output-budget.md)
> — `jq` over `cat`, capped searches, ~10 KB per result.

> **2026-12 size reduction (SA-0MWY538TB002C3DA):** `skill/ship/SKILL.md` was
> condensed from 47,311 to ~25,500 bytes so it stays an agent-facing operational
> brief. Every gate, flag, exit code, step and safety rule is retained; the
> verbose rationale, incident narratives and implementation detail referenced
> here remain the canonical deep reference. See
> [ship-skill-size-reduction-report.md](ship-skill-size-reduction-report.md).

## Work-item exemption

**No work item is required for a release.** Running a release
(`/skill:ship release`, `run-release.js`) is a work-item-exempt maintenance
action: do **not** create a release work item (nor ask the operator to create
one). This is distinct from the automatic **closure** of `in_review` work items
after a verified release (Release Process step 12, `closeWorkItemsAfterRelease`),
which needs no release work item to exist. See
[skill/ship/SKILL.md](../../skill/ship/SKILL.md#when-to-use).

## Internal Scripts and Modules

All scripts below are internal implementation details — they are not exposed as user-facing actions. The only user-facing action is `release`.

| Script | Purpose |
|--------|---------|
| `./skill/ship/scripts/run-release.js` | Release wrapper (includes gating and the verified post-release tail: verify → notify → close → cleanup → dev sync last, non-fatal) |
| `./skill/ship/scripts/release/merge-dev-to-main.sh` | Canonical release merge script |
| `./skill/ship/scripts/release/assert-build.mjs` | Fatal build/type-check gate on the merged dev→main tree (`readBuildScript`, `assertBuild`) — blocks the release on a build failure, independent of the non-fatal derived-file regeneration (SA-0MWKQ5TXL005CLX5) |
| `./skill/ship/scripts/release/changelog-merge.js` | CHANGELOG.md dev→main merge helper and post-merge release-section guard (`extractReleaseSection`, `insertReleaseSection`, `mergeReleaseSection`, `guardReleaseSection`; SA-0MVXY0VPC002B0MO) |
| `./skill/ship/scripts/release/generate-changelog.js` | CHANGELOG.md generator (LLM player descriptions, release focus, shared LLM caller and the prior-release digest / wording-rule helpers) — see [Changelog de-duplication and wording rules](#changelog-de-duplication-and-wording-rules-sa-0mx915uar004cll5) |
| `./skill/ship/scripts/release/doc-gate.js` | Release documentation gate (`runDocGate`, `classifyItemVerdict`, `resolveAuthorModel`, `guardWorklogImmutability`, `DOC_GATE_EXIT_CODE = 15`) — per-item verdicts from the doc-review completeness stage, then the doc-review editing pass; injectable worklog/git/filesystem/doc-review boundaries (SA-0MXN5RUOQ001KYE1) |
| `./skill/ship/scripts/release/bump-preflight.js` | Version-bump preflight (read-only): gathers `stage: in_review` release candidates, enriches each with `## Impact`/user story, type, priority and a description excerpt, and renders the review packet with the `patch`/`minor`/`major` outcomes computed by `bump-version.js` (`gatherReleaseCandidates`, `enrichCandidate`, `renderReviewPacket`, `runBumpPreflight`; SA-0MWFVQWGN006G4KA) |
| `./skill/ship/scripts/release/preflight-summary.js` | Pre-release preflight summary (read-only, always exit 0): combines the bump review packet with release readiness — audit backlog counts (`planAuditRefresh`: fresh / missing / stale / transient / genuine failing / errors) and top-level candidates not yet producer reviewed (`getTopLevelCandidateItems` + `checkProducerReviewStatus`, `needsProducerReview` true/unknown) — (`summariseAuditPlan`, `summariseProducerReview`, `gatherReadiness`, `renderPreflightSummary`, `runPreflightSummary`) |
| `./skill/ship/scripts/release/bump-decision.js` | Pure version-bump decision rules for the evaluation step (`shouldAskProducer`, `buildJustification`, `resolveApproval`, `normaliseProducerDecision`) — no subprocess, no filesystem access, no mutation (SA-0MWFVQX4W0080O86) |
| `./skill/ship/scripts/release/bump-version.js` | Version bump arithmetic and version-source resolution (`bumpVersion`, `resolveVersionSource`, `writeResolvedVersion`) — the only semver arithmetic in the release path; reused by the preflight |
| `./skill/ship/scripts/ship.js` | Push-to-dev helper (`pushToDev`, `pushToBranch`, `validatePushTarget`) — used by the implement workflow |
| `./skill/ship/scripts/git-helpers.js` | Branch naming/policy (`makeBranchName`, `validateBranchName`, `isBranchBlocked`) |
| `./skill/ship/scripts/check-unmerged-branches.js` | Unmerged branch detection |
| `./skill/ship/scripts/check-audit-gate.js` | Audit readiness and producer-review gating (`getCandidateItems`, `getTopLevelCandidateItems`, `checkAuditReadyToClose`, `checkProducerReviewStatus`, `resolveAuditRunner`) |
| `./skill/ship/scripts/check-final-validation.js` | Final-validation sweep (parent-coverage / out-of-scope aware; `checkFinalValidation`, `getInReviewItems`, `getItemById`, `resolveChildScope`, `findInReviewAncestor`, `classifyAudit`, `isAuditStale`) |
| `./skill/ship/scripts/check-critical-items.js` | Critical-items gating |
| `./skill/ship/scripts/check-worklog-refs.js` | Worklog refs gating |
| `./skill/ship/scripts/discord-notify.js` | Post-release Discord notification (`sendReleaseNotification`, config resolution, project pitch, release-focus extraction, changelog extraction/truncation, embed payload composition, non-blocking webhook POST) |
| `./skill/ship/scripts/remediate-spurious-closes.js` | Idempotent remediation sweep for test-suite-spuriously-closed work items (SA-0MSJ2XMQL006CVQS) |

## Usage
### Code Freeze

While a release is running, the ship skill sets a **Code Freeze marker** at
`.worklog/code-freeze.json` (cross-repo contract WL-0MSBU4KMA004PKSR):

```json
{ "active": true, "reason": "ship release in progress", "startedAt": "<ISO>", "pid": <pid> }
```

The marker is written **before** the gating checks run and cleared on **every**
exit path (success, failure, abort, `--dry-run`, and gating failures) via a
`try/finally` in `run-release.js` and an `EXIT` trap in
`merge-dev-to-main.sh`. While the marker is present, the implement skill
refuses to start new implementation work (fail-open: a missing/corrupt marker
never blocks implementation). A stale marker from a crashed release can be
removed manually by deleting `.worklog/code-freeze.json`.

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success — a normal release completed, or (for `--finish-release <version>`) the verified post-release tail completed with no merge/PR/tag/bump/freeze |
| 1 | General error — including a **release script that terminated without an exit status**: killed by a signal (OOM killer, operator kill) or a spawn that never started (`EAGAIN`/`ENOMEM` under host pressure). The wrapper fails closed — the same recovery as the timeout path (restore the start branch, delete/name this run's orphan `release/dev-to-main-*` branch), naming the signal or spawn error — instead of coercing `spawnSync`'s `status: null` into success and running the post-release steps against a tree with no release (`MS-0MX6N0WQ6003ZWVW`) |
| 2 | Missing release script |
| 3 | Unmerged branches found |
| 4 | PR merge failed |
| 5 | Reserved — **no longer emitted**: a `dev`-sync failure at the end of the verified post-release tail is non-fatal (the release already landed); the wrapper warns and prints the recovery command (`git push origin dev`) |
| 6 | Audit gate failure — top-level `in_review` item(s) lack a passing audit after conservative auto-remediation (missing/transient audits are re-run automatically via `audit_runner.py`; genuine "not ready to close" verdicts block immediately) |
| 7 | Critical-items gate failure (critical items not in terminal state) |
| 8 | Worklog-ref gate failure (worklog refs present) |
| 9 | Producer-review gate failure — top-level `in_review` item(s) flagged for producer review (`needsProducerReview != false`) |
| 10 | Release script timed out and was terminated (`SHIP_RELEASE_TIMEOUT_MS`, default 3 600 s = 60 min; the merge script's full-suite step takes ≈ 1 982 s). The wrapper restores the start branch and deletes this run's orphan `release/dev-to-main-*` branch when it is unpushed and PR-free, reporting exactly what it restored and deleted (or refused, with the reason) |
| 11 | Release merge verification failed (close-work-items step refused — no verified dev→main merge). Also the `--finish-release <version>` failure exit |
| 12 | Final-validation gate failure — top-level or **uncovered child** `in_review` item(s) have missing/stale/failing audits or a producer-review flag after conservative auto-remediation (children covered by a passing `in_review` parent audit, or excluded because the parent is deleted/non-`in_review`, never block) |
| 13 | Invalid argument — an unrecognised flag, a missing value, or an invalid/missing `--finish-release <version>`; wrapper usage printed and nothing executed |
| 14 | No newly-created release tag — the released tag already existed before this run (or the pre-run tag snapshot could not be read); all post-release steps refused |
| 15 | Documentation gate failure — a release item has `missing`/`partial` documentation reachable from `README.md` after the doc-review editing pass (or the editing pass failed / the author model was unreachable); no merge or post-release step runs |

**Missing-script fail-fast (SA-0MUIVIJFT0009ZNV):** `run-release.js` resolves the canonical release script **before** the gating checks. When no script exists it exits 2 immediately and runs no git or live-`wl` gate commands — keeping the missing-script safety path cheap, deterministic, and free of worklog side effects.

**Argument fail-fast (SA-0MV0PZYMI004SUFR):** `parseReleaseArgs(argv)` validates the wrapper's CLI arguments before the Code Freeze marker, project-root resolution and every gate. `--help`/`-h` print `WRAPPER_USAGE` and exit 0; an unknown flag, a missing value, or an invalid `--finish-release` version exits 13 with usage. Documented wrapper flags (`--dry-run`, `--force`, `--work-item-id`, `--bump`, `--skip-checks`, `--skip-doc-review`, `--refresh-audits`, `--skip-audit-remediation`, `--finish-release`) keep working, and an unknown flag can never be forwarded to `merge-dev-to-main.sh`.

**Abnormal-termination fail-closed (MS-0MX6N0WQ6003ZWVW):** a `spawnSync` result with `status: null` means the merge script never produced an exit status — it was killed by a signal (OOM killer, operator kill) or could not be started at all (`EAGAIN`/`ENOMEM` under host pressure). The wrapper used to coerce that into success (`child.status || 0`), so an unrun release printed its timing report, ran the post-release steps (`⚠ Unable to determine released version. Skipping close work items step.`) and exited 0 — leaving the checkout on the orphan `release/dev-to-main-*` branch with a partial bump and none of the timeout recovery. It now distinguishes the two abnormal cases: `ETIMEDOUT` keeps the timeout path (recovery + exit 10), and any other missing status runs the same recovery and exits 1 after naming the signal or spawn error. `tests/unit/test-run-release-timeout-recovery.mjs` pins this deterministically with a release script that kills itself (`kill -9 $$`); the timeout subtests of the same file retry **once** when a run ended through that abnormal path, because their 2 s `SHIP_RELEASE_TIMEOUT_MS` budget is real wall-clock behaviour and a saturated host can fail the spawn before the timeout fires.

**Partial-release recovery (`--finish-release <version>`, SA-0MWXMTSKH0085UZZ):** a release that landed on `main` but whose tail never ran cannot be finished by re-running the normal flow — the released tag already exists, so the newly-created-tag gate refuses it (exit 14). `runFinishReleaseAction(flags)` is the supported recovery: it runs **only** the verified post-release tail via `runVerifiedPostReleaseTail()` (verify merge → notify → close items → cleanup → sync `dev` last), with no merge, no PR, no tag creation, no version bump and no Code Freeze marker, and it exits **before** `setCodeFreezeMarker`/`runReleaseImpl` (mirroring the `--refresh-audits` pre-flight). Provenance comes from `verifyReleaseMerge()` (the tag exists on `origin` and is an ancestor of `origin/main`) instead of the pre-run tag snapshot, and the verified tail is passed explicit `{ tagCreatedByThisRun: true }`; the notification remains fail-closed by default, so the confirmed release is announced exactly once per run (a re-run re-announces — documented, accepted, no dedupe store). Closure is idempotent via the `Shipped in v<version>` marker. Exit codes: 0 success, 11 merge verification failed, 13 invalid/unknown argument (nothing executed).

**Newly-created-tag gate (SA-0MV0PZYMI004SUFR):** `snapshotReleaseTags()` records `git tag --list` immediately before the merge script runs. At the verification step the released version is accepted only when `v<version>` was absent from that snapshot (`isNewlyCreatedTag(version, preRunTags)`); otherwise the wrapper exits 14 without running any post-release step. A `null` snapshot (unreadable git tags) fails closed. This is strictly additive to `verifyReleaseMerge` — both gates must pass before work items are closed.

## Audit & Producer-Review Gates

`check-audit-gate.js` provides the two readiness gates evaluated during a
release (before the dev→main merge):

### Strict audit mode (SA-0MW0JJ36Z000AF57)

The release gate must never accept a **permissive** audit pass (one that
excused unrelated unit failures). Every audit the gate runs passes
**`--strict`**, and the manual remediation commands it surfaces include
`--strict`:

- `check-audit-gate.js` — `runAuditCommand` default and the surfaced
  remediation commands (`buildRemediationCommand`, producer-review
  remediation, the time-stale `--strict --force` re-audit hint).
- `check-final-validation.js` — `runAuditCommand` default.
- `refresh-audits.js` — pre-flight `runAuditCommand` default.
- `audit-remediation.js` — the `OFFLINE_AUDIT_REFRESH_HINT` batch command
  (`batch --strict`).

Because the audit freshness gate records the mode that produced a stored
pass, a strict ship run never reuses a permissive “Yes” — it re-runs. See the
audit reference's [Test-failure modes](audit-skill-reference.md#test-failure-modes--strict-and-permissive-sa-0mw0jj36z000af57).

### Candidate scoping (top-level only)

Both gates operate on **top-level** `in_review` items (`parentId == null`),
never children — a child's audit and producer review are covered by its
parent's, so a child-level gap must never spuriously block a release.

- `getCandidateItems()` — queries `wl list --stage in_review --json`, piped
  through `jq` so only `{id, title, needsProducerReview, parentId}` crosses
  into the execSync buffer (ENOBUFS-safe single query, SA-0MSLW5P7J0068UFZ).
- `getTopLevelCandidateItems()` — sibling of `getCandidateItems()` that
  filters to `parentId == null`; used by both gates. Orphaned `in_review`
  items (no parent) are top-level and remain gated.

### Audit readiness gate (exit 6)

> Release runs always audit **strictly** (`--strict`, see above): a permissive
> pass with excused failures never satisfies the gate.

`checkAuditReadyToClose()` checks each top-level item via
`wl audit-show <id> --json` and classifies it:

- **Genuine "not ready to close"** verdict — blocks immediately, **no**
  re-audit attempt.
- **Missing audit** or **transient** audit (timeout, provider error,
  FailureNotice per `isTimeoutOrTransientAudit`, the machine-readable
  transient classification token `transient (verdict_(assembly|persistence)_failure)`
  in `rawOutput`/`summary`, or the runner's infra-fallback descriptors
  `Pi model output could not be parsed` / `Audit concurrency limit reached`
  — WL-0MW2F2T1I001ZNH7 parity) — **conservative
  auto-remediation**: the gate re-runs the audit via
  `resolveAuditRunner()` (in-repo `skill/audit/scripts/audit_runner.py`
  preferred, global `~/.pi/agent/skills/audit/scripts/audit_runner.py`
  fallback) with `audit_runner.py issue <id>`, then re-checks
  `wl audit-show`. The item blocks **only if it still fails after the
  re-run**; successful remediations are reported in `remediatedItems`.
  A transient-classified item is reported with a transient/remediable
  reason (`re-audit recommended`) and is **never** reported with the
  genuine-verdict reason `Audit verdict: not ready to close`.
- **Remediation-runner failure/timeout** — treated as blocking for that item
  with the manual remediation command surfaced; never silently passed.

**Bounded, per-attempt-clamped remediation (WL-0MW32YZP7005LZ5B):** in-gate
remediation is bounded by `audit-remediation.js` — a per-item timeout
(`SHIP_AUDIT_REMEDIATION_TIMEOUT_MS`, default 29 min), a total wall-clock
budget (`SHIP_AUDIT_REMEDIATION_BUDGET_MS`, default 30 min) and an attempt cap
(`SHIP_AUDIT_REMEDIATION_MAX_ITEMS`, default 5). The per-item default is
**strictly below** the total budget, and every attempt is clamped to the
budget's remaining wall clock (`RemediationBudget.clampedTimeoutMs()` =
`min(per-item, remaining)`) by the audit gate, the Step-3.7 final-validation
sweep and `refresh-audits.js`. Before the clamp, the two defaults were equal
and a single attempt that overran by 65 s consumed the whole gate budget
(`1865s of 1800s`). Exhaustion blocks the remaining items with an
offline-refresh instruction. Full configuration table:
[`skill/ship/docs/dev/ship-skill-reference.md`](../../skill/ship/docs/dev/ship-skill-reference.md).

**Content-freshness contract (SA-0MVTU2643004QTQN):** content-fresh audits are
trusted regardless of `updatedAt` — when the stored v2 content fingerprint
still matches the work item, the time gate never overrides that verdict, so a
`wl sync`-moved `updatedAt` can never force a re-audit of unchanged content.
The probe invocation is `audit_runner.py check-freshness <id> --json`; the
runner accepts `--json` (its output is already a single JSON object), and the
command string built by `queryContentFreshness()` is pinned to that accepted
argument shape by tests on both sides. The probe is scope-aware since
WL-0MXMR0ZK800463B6, but the release gate does not pass a code root yet: with
no `--code-root` it derives the owning-project scope, so a cross-repo item
reads stale and the gate falls back to the conservative time gate. Passing a
code root from the release gate is a follow-up, not part of this slice. In-gate remediation inherits the same
contract: when `audit_runner.py issue <id>` short-circuits on a content-fresh
audit and leaves a passing-but-time-stale verdict, the shared
`attemptAuditRemediation()` re-queries content freshness and reports the item
as passing (naming the content-fresh basis) — a **passing-but-time-stale audit
must not block** the release. Only a content-changed or unconfirmable audit
blocks, and its reason names the real condition (`time-stale but content
changed`) plus the `audit_runner.py issue <id> --force` remedy. No blocking
entry is ever emitted with the reason `Ready to close`.

The gate never mutates state destructively: it only invokes
`audit_runner.py` (which persists per its own contract) and `wl audit-show`
(read-only) — never `wl update`/`wl close` directly. Command boundaries
(`getCandidateItemsFn`, `runAuditShow`, `runAuditCommand`,
`resolveAuditRunnerFn`) are injectable so unit tests are hermetic (no live
`wl`/`audit_runner` runs).

### Producer-review gate (exit 9)

`checkProducerReviewStatus(items)` blocks on any top-level item with
`needsProducerReview != false` (`true`, `null`, or `undefined`). The
`run-release.js` Step 3.6 call site passes `getTopLevelCandidateItems()`, so
child items never block this gate either.

### Final-validation sweep (exit 12)

`check-final-validation.js` (SA-0MTMSPKEX003JGIX, SA-0MU2OY1N9000XL2H)
complements the scoped audit/producer gates. It queries **every** `in_review`
item but resolves each child's scope first (parent-coverage / out-of-scope
precedence, first match wins):

1. Parent **does not exist** (deleted) → `excluded` (out of release scope).
2. Parent stage is **not** `in_review` → `excluded`.
3. Nearest `in_review` ancestor with a **passing** audit (`readyToClose === true`) → `covered`
   (the child is skipped; its own audit/flag is not consulted). The Step-2
   audit gate is authoritative for top-level readiness, so a passing parent
   audit covers even when the conservative time-gate heuristic would label it
   stale.
4. Otherwise → `uncovered` (evaluate the child's own audit/flag).

A missing, transient, or failing (`readyToClose !== true`) `in_review`
ancestor does not provide coverage; the walk continues up the chain so a higher
passing ancestor can still cover the child.
Cycles are broken conservatively (`uncovered`). Blocking items are top-level
items or **uncovered children** with a missing/stale/failing audit or
`needsProducerReview === true`. Covered and excluded children never block and
are reported in `coveredChildren`/`excludedChildren` (with the parent id and
stage). Missing/stale/transient audits are auto-remediated via
`audit_runner.py issue <id>`; genuine "not ready to close" verdicts block
immediately with no re-audit attempt. Command boundaries (`getItemsFn`,
`getItemByIdFn`, `runAuditShow`, `runAuditCommand`, `resolveAuditRunnerFn`,
`runCloseCommand`, `dryRun`) are injectable for hermetic tests.
`--skip-checks` bypasses the gate.

### Documentation gate (exit 15)

`release/doc-gate.js` (SA-0MXN5RUOQ001KYE1, Feature 1 of SA-0MXKAJC83003ZUAT)
runs after the final-validation sweep and before the merge, inside the Code
Freeze window. For the release item set (`getCandidateItems()`, reused
unchanged) it validates each item's shipped capability has a documentation
entry reachable from `README.md`, judged by the doc-review skill's completeness
stage. The evidence is derived from the item's description/ACs/`## Impact` plus
its code surface (`## Key Files`), never from the docs themselves. Each item
gets a verdict — `documented`, `missing`, `partial` or `not-applicable` (with a
reason) — plus the satisfying doc file/heading/anchor where present.

**Explicit gameplay declaration (`## Documentation`)** — a candidate item in
a project whose gameplay surface is `src/**` (not a script, command or skill)
can declare its documentation entry directly in its description:

```markdown
## Documentation
- docs/BOT_FRAMEWORK.md#the-competent-bot
- docs/dev/bot-churn-reference.md
```

`extractDocumentationRefs` parses one repo-relative path per list item with an
optional `#anchor` (a path containing spaces must be backtick-quoted, e.g.
``- `docs/Game Design Document.md#section` ``; unquoted entries use the first
whitespace-separated token); `assessDeclaredDocumentation` validates every entry against
the doc-review link graph (`link_graph.nodes`): the path must be reachable from
`README.md` within `MAX_DOC_LINK_HOPS` (2) and a declared anchor must match a
heading anchor in that document. All valid entries yield `documented` with
`docFile`/`heading`/`anchor` evidence; an empty section or any invalid entry
(unknown/unreachable path, too many hops, escaping path, missing anchor) yields
blocking `missing` with a reason naming each problem. A present declaration is
**authoritative**: incidental capability word-matches cannot rescue an invalid
declaration. Without the section the existing capability matching runs
unchanged. The completeness report is cached per gate run (`cache.report`, both
verdicts and link-graph nodes) and re-read after the editing pass.

**Verdict schema** — each row (`classifyItemVerdict`) carries `id`, `verdict`,
`blocking` (`true` for `missing`/`partial`), `docFile`, `heading`, `anchor`
(the satisfying entry; `null` unless one was found) and `reason`. The gate
result (`runDocGate`) adds `ok`, `exitCode`, `verdicts`, `hasBlockingItems`,
`changed`, `changedFiles`, `commitHash`, `workItemId` and `pushed`.

`missing` and `partial` block the release with **exit 15**: the merge and the
entire verified post-release tail never run, and the marker is cleared on both
success and exit 15. Obviously exempt items (chore/dependency bumps, pure
internal refactors) are explicitly classified `not-applicable` with a recorded
reason and are never silently skipped; `not-applicable` without a reason is
refused. Blocking gaps feed the doc-review editing pass (Feature 2), which
creates one release-scoped doc-review work item, rewrites the documentation,
commits it and pushes that commit fast-forward to `dev` (never force, never
`main`) so the release merge captures it; the completeness evidence is then
re-read and the blocking items re-validated — any surviving gap exits 15, and a
failing gate never pushes. A doc-review failure, including an unreachable
author model (default `Local Proxy/author`, overridable via
`--model`/`DOC_REVIEW_MODEL`), also exits 15 rather than passing. Worklog
title/description/acceptance-criteria mutations are refused before reaching
`wl` (`WorklogImmutabilityError`); only reads, one release-scoped work item
(`--issue-type task`) and comments are allowed.

**Idempotency contract:** a second consecutive run against an unchanged tree
classifies every item `documented`/`not-applicable` and makes no commit, no
work item, no comment, no push and no diff (unit-tested in
`test_doc_gate.mjs`); re-running after a successful gate is a no-op, and
re-running after exit 15 re-assesses and re-attempts the editing pass fresh.
The completeness cache is invalidated whenever the editing pass ran, so
re-validation always judges the updated docs.

`--skip-doc-review` is a wrapper-only, **emergency-only** flag: it skips only
this gate (Features 1-2), logs a loud warning, is stripped from the merge script
argv, and leaves every other gate, the merge and the tail running.
`--skip-checks` continues to bypass every gate, this one included.

Unit tests: `skill/ship/tests/test_doc_gate.mjs` (module boundaries, all
injected — no live worklog/docs mutation) and
`tests/unit/test-run-release-doc-gate.mjs` (placement, exit 15, tail
suppression, bypass scope).

#### Child override / escalation contract (SA-0MUJLWPB10038Z8Q)

A child flagged `needsProducerReview=true` is resolved against its parent's
readiness instead of blocking unconditionally:

- **Escalation (uncovered child, AC2).** When no audit-ready `in_review`
  ancestor covers the child, the gate sets `needsProducerReview=true` on the
  **nearest `in_review` ancestor** (resolved by `findInReviewAncestor`) with a
  `--comment` enumerating the child id(s), and surfaces that ancestor as a
  blocking item — the escalated ancestor fails the gate (exit 12) so genuine
  producer attention still stops the release. Setting the flag also makes the
  ancestor fail the producer-review gate (exit 9) on the next run. The child
  itself is removed from the blocking set once escalated.
- **Planned override (covered child, AC1 reporting).** A covered child flagged
  `needsProducerReview=true` is reported in `plannedOverrides` (the close step
  performs the actual override).
- **Dry-run (AC4).** With `dryRun: true` no `wl` mutation is performed; a
  planned escalation is reported (`escalatedItems[].planned === true`) and does
  **not** block. The report includes a `(dry-run)` note.

`getItemByIdFn` resolves the ancestor chain and `runCloseCommand(itemId, args)`
runs the escalation `wl update`; both are injectable.

## Release Process

```bash
node ./skill/ship/scripts/run-release.js
```

**Step 0 is agent-run and precedes every script step**: the read-only pre-release
preflight summary (`release/preflight-summary.js`) is presented to the producer
alongside the version bump evaluation (below), which settles the bump before
any git mutation. When the summary shows outstanding audits, failing verdicts
or producer-review holds, pre-release remediation runs outside the release
before `run-release.js` is invoked. Steps 0.1–12 are
executed by `run-release.js` / `merge-dev-to-main.sh`, with steps 8–12 forming
the shared `runVerifiedPostReleaseTail()` helper.

0. **Pre-release preflight summary and version bump evaluation (agent-run, in-session)** — the agent runs the read-only `release/preflight-summary.js` to render one summary combining the bump packet with audit readiness counts (fresh / need audit / genuine failing verdicts / errors) and top-level items not yet producer reviewed, and presents it to the producer before starting the full release; it then runs the bump preflight (`release/bump-preflight.js`), judges the release from the shipped items' content, and chooses exactly one bump: `patch` proceeds automatically; `minor`/`major` require the producer's approval **in the PI session** before any merge, tag, PR or worklog close (a headless run that cannot ask stops with producer review instead of self-approving). An explicit `--bump` is an operator override. See [Pre-release preflight summary](#pre-release-preflight-summary) and [Version bump evaluation](#version-bump-evaluation-sa-0mw978one008wmib).
0.1. **Locate the release script (fail-fast, SA-0MUIVIJFT0009ZNV)** — resolves the canonical release script (skill-level or repository-level) **before** the gating checks and exits 2 immediately if absent; no git or live-`wl` gate commands run.
0.5. **Parse wrapper arguments (fail-fast, SA-0MV0PZYMI004SUFR)** — `parseReleaseArgs()` runs before the Code Freeze marker and every gate. `--help`/`-h` print usage and exit 0; an unknown flag exits 13. Nothing is executed for either path.
1. **Unmerged branches check** — aborts with report if branches pending; `--skip-checks` bypasses.
2. **Pre-flight checks** — verifies `gh`, `wl`, clean worktree.
3. **Critical-priority items check** — aborts with exit 7 if non-terminal critical items exist.
3.5. **Final-validation sweep** — aborts with exit 12 if any top-level or **uncovered child** `in_review` item has a missing/stale/failing audit or a producer-review flag after conservative auto-remediation. Children covered by a passing `in_review` parent audit, or excluded (parent deleted / not `in_review`), are skipped and reported.
3.8. **Documentation gate** — per-item documentation validation over `getCandidateItems()` feeds the doc-review editing pass (one release-scoped work item; its docs commit is pushed to `dev` before the merge); a surviving `missing`/`partial` verdict aborts with exit 15 before the merge and the post-release tail. `--skip-doc-review` skips only this gate with a loud emergency-only warning.
4. **Merge commit** — fetch latest dev/main, create `--no-ff` merge commit.
5. **PR creation** — push to `release/dev-to-main-<timestamp>`, create PR targeting `main`.
6. **Status check wait & merge** — if the PR has status checks, waits for them to pass (default 10 min), then `gh pr merge --merge --delete-branch`. If the PR has **no** status checks (no CI configured), the merge proceeds immediately. `--force` skips the wait.

   The wait is **completion-aware** (SA-0MVDP9B83004UD5E): the wrapper launches the background poller [`wait_for_pr_checks.py`](../../skill/ship/scripts/release/wait_for_pr_checks.py) (which polls `gh pr view --json statusCheckRollup` and writes a terminal outcome marker), then waits on it with the shared helper [`wait_for_job.py`](../../skill/shared/wait_for_job.py) — returning the moment the poller completes, with a heartbeat, rather than after a fixed `sleep 10` poll loop. See [background-job etiquette](../../skill/shared/background-job-etiquette.md). When the background-job tooling is absent (a pre-SA-0MVCX570P003VLBK install) the wrapper falls back to a single bounded `gh` query — never a fixed-sleep loop.
7. **Audit logging** — records merge hash, PR URL in worklog.
8. **Verify the release merge (gating)** — `verifyReleaseMerge(version)` (SA-0MSJ2XMQL006CVQS): the close step only runs after the release actually landed on main. Both conditions must hold:
   - the released version tag `v<version>` exists on origin (`git ls-remote`), and
   - the tag commit is an ancestor of `origin/main` (`git merge-base --is-ancestor`).
   If verification fails, the release aborts with **exit code 11** and **no work items are closed** — a spurious "Shipped" record cannot be created without a real dev→main merge.
   **Newly-created-tag gate (SA-0MV0PZYMI004SUFR):** before this step, `snapshotReleaseTags()` captures the pre-run tag list; `isNewlyCreatedTag(version, preRunTags)` requires `v<version>` to be absent from it. A stale tag (or an unreadable snapshot) aborts with **exit code 14** and runs no post-release step, so an old reachable tag read by `git describe` can never trigger a close.
9. **Discord release notification (non-blocking)** — `sendReleaseNotification({version, prUrl, projectRoot})` (SA-0MSQ6K7Z1002H14Z): posts release details + changelog to a configured Discord channel. Runs only after Step 8 (merge verification) succeeds — never on `--dry-run` or failed releases. See [Discord release notification](#discord-release-notification) below.
10. **Close work items (non-blocking)** — `closeWorkItemsAfterRelease(version)`: closes `in_review`/`completed` items with `needsProducerReview === false`. A child with `needsProducerReview = true` whose nearest `in_review` ancestor is audit-ready (`readyToClose === true`) is **overridden**: the flag is cleared (`wl update <child> --needs-producer-review false`), an explanatory comment naming the authorising parent is recorded, and the child is closed (SA-0MUJLWPB10038Z8Q AC1). The override is authorised **only** by the parent's passing audit — never by status alone (AC3). Items with `needsProducerReview = null`/`undefined`, or `true`-but-uncovered, are skipped and logged as "Skipped (needs producer review)". Candidates whose `--force` close would sweep descendants **outside** the candidate set are **refused** and reported (SA-0MU2OY1N9000XL2H AC9/AC10). Under `--dry-run` no override/close mutation is performed (AC4). Logs warnings on individual close failures. **Close verification (SA-0MUXA5ZNZ0019QY5):** every attempted close is re-read through the injectable `getCloseStateFn` boundary (default `getItemLifecycle`); an item is counted as closed only when the persisted lifecycle is `status: completed` **and** `stage: done`. A close that exits 0 but does not persist — the concurrent-`wl sync` lost-update race (WL-0MUXA5RI2009EUTJ) — is retried exactly once and re-verified; if still not terminal (or the read throws/returns `null` — fail-safe) the item is listed in `unclosedCount`/`unclosedItems`, `success` is `false`, and the summary never claims blanket success. The step remains non-blocking.
11. **Post-release branch cleanup (non-blocking)** — `runPostReleaseCleanup()` prunes merged local branches and stale remote branches; failures are logged as warnings and never change the release exit code.
12. **Sync dev with main (LAST, non-fatal)** — `syncDevWithMain()`: fetch, checkout `dev` deterministically (`resolveDevCheckoutCommand()` probes the local ref: `git checkout dev` when it exists, else `git checkout -b dev --track origin/dev` — a missing local `dev`, e.g. pruned by cleanup, is recreated unambiguously even when a second remote also advertises `dev`, SA-0MX9P7BTP005IHM6), merge `origin/main`, push. Runs **after** the verified tail so the only network-dependent step can never suppress the notification, closure or cleanup: a failure logs a loud `⚠️` warning naming the error and the exact recovery command `git push origin dev`, and leaves the exit code at 0. Exit code 5 is **reserved** and no longer emitted by a full release. **Transport retry (SA-0MWXMTQ4Q001N0WJ, parent SA-0MWXIY8D2001DGZ0 AC3):** transport-class failures (connection reset / closed by remote host, `RPC failed`, early EOF, TLS/proxy, DNS resolution, timeouts) are retried with exponential backoff — default 3 attempts, 500 ms then 1 000 ms, with `attempts`/`backoffMs`/`sleep` injectable for tests — and every retry replays the whole fetch → checkout → merge → push sequence from a fresh `git fetch origin --prune`. The classifier is a strict allowlist (`TRANSPORT_ERROR_PATTERNS`, `isTransportError()`) because `git merge`/`git push` are not idempotent: deterministic failures (merge conflict, non-fast-forward `[rejected]`, missing ref) and anything unrecognised abort on the first attempt. The returned `{ success, message, attempts }` names the attempt count and the last error, and the tail logs how many attempts a successful sync needed.
    > Release ops run from **main checkout**, not worktrees.

### Pre-release preflight summary

`release/preflight-summary.js` is the ship skill's initial read-only step before
any gate, Code Freeze marker or git mutation. It composes the existing
boundaries — no duplicated candidate query, semver arithmetic or audit
classification:

- **Version bump packet** — `runBumpPreflight()` (`./bump-preflight.js`).
- **Audit readiness** — `planAuditRefresh()` (`../refresh-audits.js`): counts
  fresh passing audits, items needing an audit (`missing` / `stale` /
  `transient`), genuine failing verdicts and audit query errors, with the item
  ids per bucket.
- **Producer review** — `getTopLevelCandidateItems()` +
  `checkProducerReviewStatus()` (`../check-audit-gate.js`): counts top-level
  candidates (children are covered by their parent) whose
  `needsProducerReview` is `true`/`null`/`undefined` (fail-safe unreviewed) vs
  `false` (reviewed).

All three boundaries are injectable, so tests never read the live worklog or
real git state. Fail-safe: an empty/unreadable source appends a warning and
reports that measure as `unavailable`; the module never throws and the CLI
always exits 0. The rendered packet contains the bump packet, a readiness
counts table, per-bucket item lists and a recommended next step
(remediation required vs proceed). The agent presents this summary to the
producer **along with the minor/patch bump check** before starting the full
release.

### Pre-release dry-run and doc-gate author-path self-check (SA-0MY1K5BQ50086T39)

The pre-release dry-run (`run-release.js --dry-run --bump <bump>`) is a
**read-only** full-gate preview run before Code Freeze. It traverses the entire
gate ordering **without short-circuiting** — unmerged branches (3), audit
readiness (6), critical items (7), worklog refs (8), producer review (9), final
validation (12), documentation gate (15) and the doc-gate author-path
self-check — records one verdict per gate in evaluation order and prints
`renderDryRunReport(verdicts)`:

- one row per gate (`PASS` / `FAIL (exit N)` / `SKIP` under `--skip-checks`),
  the blocking detail and every per-item documentation verdict;
- a final `Pre-release dry-run verdict: PASS|FAIL — first failing gate ...`
  line. The process exits with the first failing gate's code, and only when
  every gate passes does it proceed to the `--dry-run` merge-script invocation.

**Non-mutation (AC3).** A dry-run never mutates the live worklog, main checkout
or branches:

- Step 2 (`checkAuditReadyToClose`) and Step 3.7 (`checkFinalValidation`) are
  called with `skipRemediation: true` in addition to `dryRun: true`, so no
  in-gate audit remediation or producer-review escalation runs.
- Step 3.8 passes `dryRun: true` to `runDocGate()`: the gate assesses
  completeness and runs the author-path self-check, but **never** invokes the
  doc-review editing pass (no `wl create`/comment/update, no doc commit, no
  push to `dev`). A doc gap returns `ok: false`, `wouldAuthor: true` (the real
  release would send it to the editing pass); a failing self-check fails the
  dry-run with exit 15.
- `merge-dev-to-main.sh --dry-run` skips `git fetch --prune`, branch creation,
  checkout, the merge commit and the tag, printing the planned actions only
  (the Code Freeze marker is still set and cleared by the `EXIT` trap).
- The wrapper still prints the verdict report to stdout; the **agent** records
  it as a comment/report on the relevant work item (`wl comment add` extended
  with the captured report) — the dry-run itself performs no worklog mutation.

**Doc-gate author-path self-check (AC2).** `runDocGateSelfCheck({
projectRoot, env, ...boundaries })` in `release/doc-gate.js` validates the three
defect classes that hit real releases, read-only:

1. **Worklog filing path** (`checkWlCreatePath`): `buildWorklogCreateArgv()`
   must invoke the shared identity-aware filing helper CLI
   (`skill/shared/finding_filing.py`, SA-0MYASQVO9009HJ5V) with `--code`,
   `--file` and `--title` flags (never the positional-title form of
   SA-0MY0PA10G0066IQZ, never a bare `wl create`), have no unexpected
   positional arguments, and the installed helper's `--help` must advertise
   `--title`, `--code` and `--file`. The helper files the
   `Release documentation review` item once per project/scope identity
   (`DOC-REVIEW-RELEASE:<scope>`) and reuses it with an occurrence comment on
   a repeated filing.
2. **Author JSON path** (`defaultAuthorPathCheck`): a `python3` probe imports
   the doc-review skill's production `doc_review._extract_edit_json` and checks
   plain, markdown-fenced and prose-wrapped JSON payloads parse to an `edits`
   list, and that `llm_author.resolve_model` / `resolve_timeout` /
   `resolve_base_url` resolve valid model, timeout (> 0) and http(s) URL values.
   No LLM call is made.
3. **Commit/push permissions** (`checkCommitPermissions`): the checkout is a
   git work tree on `dev`, `git config user.name`/`user.email` are set, and a
   non-mutating `git push --dry-run origin HEAD:refs/heads/dev` succeeds.

It is exposed as a standalone pre-Code-Freeze CLI:

```bash
node release/doc-gate.js --self-check [--json] [--root <path>]
# exit 0 all checks pass, 1 any check failed, 2 invalid usage
```

and is included as the `doc-gate-author-self-check` verdict row in a
`--dry-run` report (`runDocGate({ dryRun: true })` returns `selfCheck`).

Tests: `skill/ship/tests/test_doc_gate.mjs` (dry-run gap/clean/self-check
behaviour + filing-argv, author JSON, commit-permission checks),
`skill/ship/tests/test_doc_gate_filing.mjs` (helper-CLI filing argv and
repeat-filing idempotency against a throwaway worklog store),
`tests/unit/test-run-release-doc-gate.mjs` (dry-run full-gate traversal,
ordered verdict report, first-failure exit, doc-gate `dryRun` threading) and
`tests/test_release_dry_run_readonly.py` (`merge-dev-to-main.sh --dry-run`
leaves checkout, branches, refs, tags and status untouched).

### Pre-flight audit refresh backlog short-circuit (SA-0MY1K56MQ0051UIH)

`run-release.js --refresh-audits` (`refreshAudits()` /
`runRefreshAuditsAction()` in `refresh-audits.js`) re-audits `in_review` items
with the same bounded remediation as the gates. Because that budget clears only
a handful of items per run — the 2026-12-22 release spent ~31 minutes
re-auditing 2 of 51 items and reported 49 `skipped (budget)` — the refresh is
**backlog-aware**:

- **Threshold.** `assessRefreshBacklog()` compares the refresh backlog
  (`plan.toRefresh`, i.e. missing/stale/transient items) against
  `SHIP_AUDIT_REFRESH_BACKLOG_THRESHOLD` (default `DEFAULT_BACKLOG_THRESHOLD` =
  the bounded remediation item cap `SHIP_AUDIT_REMEDIATION_MAX_ITEMS`, 5; invalid
  or unset values fall back to the default). `run-release.js --refresh-audits`
  accepts no new flag — the threshold is env-configurable.
- **Short-circuit.** When the backlog exceeds the threshold, `refreshAudits()`
  returns **before creating the remediation budget** and invokes no audit
  runner: `shortCircuited: true`, `refreshed: []`, `stillFailing: []`,
  `skipped` = the whole backlog, `hasRemaining: true`. The message is
  `renderRemediationPlan(assessment)`: counts by missing/stale/transient,
  genuine failing verdicts and query errors, the estimated per-item effort (the
  configured per-item audit timeout, default 29 min) and total backlog effort,
  and the serial drain (`audit_runner.py issue <id> --strict` /
  `audit_runner.py batch --strict`, run serially in the background via
  `wait_for_job.py`) plus the pre-release-remediation steps. The surfaced
  commands carry no `--ship-triggered` marker (a manual command is an
  independent audit).
- **Exit code.** `runRefreshAuditsAction()` still returns **12** for a
  short-circuited backlog — it never pretends the backlog is cleared — and 12
  for any other remaining work; 0 only when nothing remains.
- **Within budget / `--dry-run`.** A backlog at or below the threshold refreshes
  as before. `--dry-run` still invokes no runner, reports the plan, and appends
  the remediation plan (prefixed “A real run would short-circuit …”) when the
  backlog exceeds the threshold.
- **Injectable boundaries.** `refreshAudits()` takes `backlogThreshold` and
  `perItemTimeoutMs`; `runRefreshAuditsAction(cliArgs, options)` forwards test
  boundaries to `refreshAudits()`.

Tests: `tests/unit/test-refresh-audits.mjs` (large-backlog short-circuit,
small-backlog refresh, `--dry-run`, rendered plan, threshold resolution, CLI
exit code 12).

### Version bump evaluation (SA-0MW978ONE008WMIB)

The release's version is chosen from what the release actually delivers, not
always from a patch default. The evaluation is **agent-run**: it happens in the
ship skill session, before any git mutation, and is deliberately not a
mechanical classifier.

**Ordering.** Step 0 in the Release Process above. It runs before the gating
checks and before `run-release.js` is invoked, so a bump is settled before any
branch, tag, PR or worklog mutation can occur.

**Evidence (read-only).** `release/bump-preflight.js` gathers every release
candidate (`getCandidateItems()` — items at `stage: in_review`) and enriches
each with `id`, `title`, `issueType`, `priority`, the `## Impact` section (or the
`## User Story` fallback) and a truncated description excerpt. It renders the
current version plus the three outcomes computed by `bump-version.js`
(`patch`, `minor`, `major` — including `z = 0` on minor and `y = z = 0` on
major). It gathers and renders only: no judgement, no mutation, and no
duplicated semver arithmetic. The candidate and detail boundaries are
injectable, so tests never read the live worklog.

**Fail-safe.** An empty or unreadable candidate set (or an unreadable version
source) reports a `patch` proposal with a warning and never throws, never
blocks a release that would otherwise succeed, and never mutates the
repository. `bump-preflight.js` always exits 0.

**Rubric (content-based).** The agent judges from the items' content — Impact,
user story and description — never from `issueType`, a label or a score:

| Bump | When the release… | Typical evidence |
| --- | --- | --- |
| `patch` | only fixes, documents or maintains existing behaviour | bug fixes, docs, refactors, dependency/tooling chores |
| `minor` | adds meaningful new capability without breaking existing behaviour | new user-facing feature, command, flag, API or workflow step |
| `major` | breaks, removes or incompatibly changes existing capability | removed/renamed command or flag, changed default behaviour, breaking API or file-format change |

**Approval gate.** `bump-decision.js` holds the mechanical half of the rule
(`shouldAskProducer`, `buildJustification`, `resolveApproval`):

- `patch` → `auto-proceed`; no producer interaction, and the `patch` defaults
  in `run-release.js` and `merge-dev-to-main.sh` are unchanged.
- `minor`/`major` → `await-approval`: the agent prints the justification (each
  contributing item id + title and why, the `old → new` version and the
  evidence used) and asks the producer **in the session**. Until the answer
  arrives, **no** git mutation, tag, PR or worklog close occurs.
- Approved → the release runs with the approved bump
  (`run-release.js --bump <approved>`).
- Declined → the bump is not applied; the decision and the producer's preferred
  bump are recorded in the session output and in a `wl comment add` on the
  release's work item (when one exists), and the release proceeds with the
  preferred bump.
- **Headless** (`headless: true` — a downtime/automated dispatch with no
  producer to ask) → `await-producer-review`: the justification is recorded,
  `needsProducerReview` is set on the release's work item (or a comment is left
  where there is no release item) and the run **stops** — a non-patch bump is
  never auto-approved.

**Auditability.** The proposed bump, the justification and the producer's
decision are recorded in the session output and, for an item-linked release, in
a work-item comment. `run-release.js` additionally echoes the bump it forwards
(`Version bump: <type> (explicit --bump|default)`), which is log-only.

**Overrides.** An explicit `--bump patch|minor|major` keeps its meaning and
precedence — it overrides the evaluation. `--skip-checks` bypasses the
branch/critical gates only and does **not** bypass the evaluation or its
approval gate. `--refresh-audits` exits before any bump is evaluated.

### CHANGELOG release-section preservation (SA-0MVXY0VPC002B0MO)

`merge-dev-to-main.sh` generates the release's `## v<version> (YYYY-MM-DD)`
CHANGELOG.md section (including the `> **Release focus:** …` marker) on the
release branch **before** merging `origin/dev`, and that section must survive
the merge.

**Ordering.** The generation step (and its `Update CHANGELOG.md for v<version>`
commit) runs before `git merge --no-ff origin/dev`. Because dev carries its own
top-of-file history (an `## Unreleased` block and previously released
sections), the merge conflicts on `CHANGELOG.md`.

**Preservation.** On that conflict the script takes dev's version
(`git checkout --theirs CHANGELOG.md`) as the baseline — keeping dev's content
— and then re-inserts the generated section through
`release/changelog-merge.js` (`mergeReleaseSection`): it extracts the generated
`## v<version>` section from the release branch's copy of the file and inserts
it after the top-level heading, exactly where `generate-changelog.js` would
have written it. The merged file therefore contains both the generated release
section (with its focus marker) **and** dev's `## Unreleased` block and
history. The old resolution took dev's whole file and discarded the generated
section — the v0.1.23 regression that left `main` without a `## v0.1.23`
heading and stripped both the release focus and the release notes from the
Discord notification.

**Abort on loss.** After the merge (conflicted or clean) the script runs
`changelog-merge.js guard` (`guardReleaseSection`) when a section was
successfully generated. If the merged tree is missing the `## v<version>`
section, the release aborts with a non-zero exit **before the tag is created**
and prints an actionable message naming the recovery source; a release can
never be tagged without its release notes. A *failed* generation keeps the
existing non-fatal contract: the generation step logs a warning, the release
continues, and the guard does not fire because no section was ever produced.

**Notification.** `discord-notify.js` logs an explicit warning naming the
version when the `## v<version>` section is absent, so a lost section is
visible in the release log instead of silently producing an embed with no
release focus and no changelog body (still non-blocking — the notification
continues).

### Changelog de-duplication and wording rules (SA-0MX915UAR004CLL5)

`release/generate-changelog.js` feeds previously published changelog text into
both LLM changelog prompts so a new entry extends earlier releases instead of
restating them, and applies one shared wording rule to every generated entry
and release focus.

**Prior-release digest (`extractPriorReleaseSummaries`).** A pure, exported
helper — no filesystem, subprocess, network or LLM access — derives a bounded
digest from the published `## v<version>` sections of `CHANGELOG.md` (for
example `## v2.2.0 (2026-12-10)`):

- **Source and order.** Sections are read in document order, newest first; any
  other level-2 heading ends the current release section. Each run reads
  `CHANGELOG.md` once (`readChangelogForDigest`) and reuses that text for the
  digest and for prepending the new section.
- **Collected text.** From each section the helper collects its
  `> **Release focus:** …` paragraph (contiguous blockquote continuation lines
  folded into one line) and its bullet entries (`- ` or `* ` lines); other
  text is ignored. Each release is emitted as a `## v<version>` heading with
  `Release focus: <focus>` and `- <bullet>` entries, with blocks separated by
  a blank line. A section with no focus still contributes its bullets; a
  section with neither contributes nothing.
- **ID-suffix stripping.** A trailing ` (SA-…)` work-item ID suffix is stripped
  from every collected focus paragraph and bullet entry before it enters the
  digest.
- **Fixed bounds.** Most-recent-first, at most the **5 releases**
  (`PRIOR_RELEASE_DIGEST_MAX_SECTIONS = 5`) and at most **1 200 total
  characters** including release headings and line breaks
  (`PRIOR_RELEASE_DIGEST_MAX_CHARS = 1200`). Entries are added whole until the
  next would exceed the character cap, so truncation is deterministic and
  never splits a line mid-entry. Callers and tests may lower either bound via
  the optional `opts.maxSections` / `opts.maxChars` (invalid or missing values
  fall back to the exported constants; non-positive bounds yield `''`).
- **Empty / missing-changelog degradation.** A missing (`undefined`/`null`),
  empty, whitespace-only, non-string or unparseable changelog returns `''` —
  the digest never contains an interpolated `undefined` or `null`. In the run
  itself a missing `CHANGELOG.md` yields an empty digest (and the file may be
  created); an unreadable file logs a warning, yields an empty digest and is
  **not** overwritten (previous releases are preserved).

The digest is logged once (`Prior-release digest: N entries, M characters`)
and passed as `priorReleaseDigest` to both generators — `categorizeItems()` →
`generatePlayerDescription()` for the per-entry description prompt, and
`generateReleaseFocus()` for the release-focus prompt. When non-empty,
`buildPriorReleaseInstructions()` adds an `Already published — do not restate
the work below:` block carrying the digest and instructing the model to either
differentiate restated work by focus area or state explicitly that the new
change extends/builds on the earlier one. When the digest is empty the prompts
are unchanged (no prior-work block).

**Wording rule (`CHANGELOG_WORDING_RULES`).** One exported constant holds the
wording rule and is interpolated verbatim into both prompts (no duplicated
literal): name the area that changed and express the outcome as intent instead
of opening with an absolute outcome/status claim such as "Prevent bar from
crashing", "X no longer fails" or "now always works". The rule carries one
contrasting before/after example — `"Prevent bar from crashing…"` →
`"Hardened foo to prevent bar from crashing when …"` — and requires UK English
spelling.

**Non-blocking contract.** Digest extraction and prompt enrichment are
advisory: no `CHANGELOG.md`, an empty digest, or an LLM failure (no configured
key, HTTP/network error, timeout or malformed response) degrades to the
previous behaviour — the prompts run without the prior-work block, a missing
LLM falls back to the raw item title and omits the release focus — and never
fails a release.

### Version source convention (SA-0MVN2B0DJ00135W0)

`release/bump-version.js` resolves the version source by convention instead of
requiring `package.json`, so a Python-only repo can be released through the same
canonical pipeline:

1. `package.json` (repository root) when it declares a string `version` field;
2. else `pyproject.toml`'s `[project].version`.

When neither declares a version the helper exits non-zero with a single
combined, actionable message that names **both** candidate files and why each
was rejected (missing file, no `version` field, `dynamic = ["version"]`, a
legacy `[tool.poetry].version`, or an unparseable value).

**pyproject.toml editing.** Node has no built-in TOML module, and a
parse/serialise round-trip would rewrite the document (dropping comments,
reordering keys), so the edit is line-based and section-aware: only the
`version = "…"` (or single-quoted) line inside the `[project]` table is
rewritten, preserving the quote style, any trailing comment, all other tables
and every other byte — line endings included. `--dry-run` never writes, and the
rewritten document is produced (and validated) before the write, so a failed
bump leaves no partial `pyproject.toml`.

**Staging.** `merge-dev-to-main.sh` resolves the same convention into
`VERSION_FILE` and stages that file (`git add "$VERSION_FILE"`); its post-merge
conflict auto-resolution keeps the bumped version for both `package.json` and
`pyproject.toml`. A slight wording change accompanies it: the success line now
reads `Version bumped to v<version> (<file>)`.

**Diagnostics.** The bump failure path no longer discards the helper's stderr —
the release log shows the actionable cause, which is what made the original
TTS v0.1.1 release spend time on an opaque "Check that package.json has a valid
version field" message.

**Unchanged downstream steps.** Changelog generation reads commit history, and
derived-file regeneration only runs when `package.json` declares a
`scripts.build`; both behave exactly as before for Python-only repos (the
derived-file step is a non-fatal no-op).

### Build / type-check gate (SA-0MWKQ5TXL005CLX5)

`release/assert-build.mjs` is the release's **fatal** build assertion. It is
invoked by `merge-dev-to-main.sh` after the derived-file regeneration step and
before the tag, alongside the full-suite gate:

- It reads `package.json` `scripts.build` and runs `npm run build` on the
  merged tree. **A build failure exits non-zero and blocks the release** before
  tagging/PR/promotion; the compiler output is streamed into the release log.
- **No `scripts.build` → documented no-op** (exit 0), so repos without a build
  are unaffected.
- **Independent of regeneration.** `regenerate-version.js` runs the same build
  **non-fatally** to commit regenerated derived files; that non-fatal contract
  governs *committing* only. A build *failure* is always fatal here, so the
  release can never rely on the regeneration step to catch it.
- **Why it exists.** The full-suite gate runs tests, and every test runner
  (vitest, `node --test`, pytest) transpiles/interprets without type-checking.
  The v1.0.30 incident shipped a merge that dropped an export while leaving
  its consumers (9 `TS2305`/`TS2724` errors) because the suite was green and
  the build step was non-fatal.
- **`SHIP_BUILD_SKIP=1`** bypasses it, mirroring `SHIP_TEST_SKIP`: explicit,
  documented and logged loudly by the script; not recommended. A missing
  `assert-build.mjs` sibling fails the release **closed** (like the
  full-suite gate's missing `run_tests.py`).
- **Project-side configuration error.** The gate is only as strong as the build
  script. A `build`/`typecheck` command must cover the whole source tree,
  package subtrees included: a root `tsc` whose `include` is `["src/**/*"]`
  does **not** cover `packages/*`, and is called out as a project-side
  configuration error rather than silently accepted.

Tests: `tests/test_release_build_gate.py` (end-to-end: red build blocks before
any tag, green proceeds through the tag, no-build no-op, bypass, dry-run,
missing-helper fail-closed) and `tests/node/test-assert-build.mjs` (pure
decision boundary and CLI exit codes).

### Child producer-review override (close step)

`closeWorkItemsAfterRelease(version, options)` accepts these injectable
boundaries (all hermetic-test friendly):

- `getCandidateItemsFn` — candidate query (defaults to `getCandidateItems()`).
- `getDescendantsFn` — descendant resolver for candidate-set scoping.
- `getAncestorAuditFn(item)` — resolves whether a child is `covered` by an
  audit-ready `in_review` ancestor (defaults to `resolveCandidateCoverage`,
  which reuses the final-validation `resolveChildScope` walk so the close step
  and Step 3.7 share identical semantics). Only `covered` authorises the
  override.
- `runOverrideCommand(childId, ancestorId, reason)` — clears the child flag and
  posts the explanatory comment (defaults to `wl update <child>
  --needs-producer-review false` + `wl comment add <child> ...`).
- `runCloseCommand(itemId, reason)` — closes a candidate.
- `getCloseStateFn(itemId)` — post-close verification boundary; re-reads the
  item's persisted `{status, stage}` and defaults to `getItemLifecycle` (a live
  `wl show`). An item counts as closed only when `status === "completed"` and
  `stage === "done"`; an exit-0-but-unpersisted close is retried once, then
  reported in `unclosedItems` (SA-0MUXA5ZNZ0019QY5). A throwing/`null` read is
  fail-safe (treated as unclosed). Tests must inject this boundary so the suite
  never reads the live worklog.
- `dryRun` — when true, planned overrides/closes are reported but no mutation
  is performed.

The result includes `overriddenCount` / `overriddenItems` so the planned
overrides are auditable, and `unclosedCount` / `unclosedItems` so a close that
failed to persist is visible by id rather than silently counted as a success.

### Discord release notification

After a successful, verified release (`verifyReleaseMerge` passed, Step 9), `run-release.js` invokes `sendReleaseNotification()` from `discord-notify.js` alongside the close-work-items step. It is a post-release, non-blocking concern.

**Hook point:** in `run-release.js`, inside the `if (version)` block after `verifyReleaseMerge(version)` succeeds, wrapped in its own `try/catch` — a defect in the notification module can never fail the release.

**Provenance guard (AC5, SA-0MV0QEI3Q0063KH3):** the wrapper forwards the pre-run `git tag --list` snapshot (`preRunTags`) captured before the merge script ran. Before resolving the webhook or building a payload, `sendReleaseNotification` independently refuses to send when the resolved version's tag already existed before the run (or the snapshot could not be read) — returning `{ success: true, notified: false, skipped: true, reason: 'version tag not created by this run' }`. This is defence in depth beneath the wrapper's newly-created-tag gate (Step 8), so the project channel is never told a release shipped when none did (the 2026-10-09 incident).

**Config schema** (key: `discord.webhook_url`):

| Priority | File | Notes |
|----------|------|-------|
| 1 (project private) | `<project>/.worklog/config.private.yaml` | Gitignored — recommended location for secrets; copy from `.worklog/config.private.yaml.example` |
| 2 (project) | `<project>/.worklog/config.yaml` | Tracked; non-secret settings only — never store the webhook here |
| 3 (global) | `~/.pi/agent/config.yaml` | Global fallback, outside any repo |

The first file that defines `discord.webhook_url` wins. Neither set → the step logs an info message, skips, and the release completes normally (not an error).

**Project elevator pitch** (key: `projectDescription`, SA-0MUU45U8Q008MKGK):

`projectDescription` is an optional top-level scalar read with the **same three-layer precedence as `projectName`** (project private → project → global). When set it is used verbatim as the leading pitch paragraph of the embed description.

When `projectDescription` is unset the pitch is generated from the leading prose of the project `README.md` (the block before the first `##` heading, capped at ~1000 characters) via the shared, provider-configurable LLM caller (`skill/ship/scripts/llm.js`), summarised into 2–3 sentences. By default the caller uses the DeepSeek API (`DEEPSEEK_API_KEY`); setting `LLM_BASE_URL`/`LLM_MODEL` retargets it at the local proxy's `author` model (see [LLM caller configuration](#llm-caller-configuration-sa-0mx10flai002lebe)). When generation is unavailable — no configured key for the default DeepSeek provider, LLM/network error, or missing/unreadable README — the pitch paragraph is **omitted** and the notification still sends. The generated pitch is never persisted to `config.yaml` (no tracked-file mutation during a release).

**Call-to-action** (key: `cta`, SA-0MUWCIFU2006K39K):

`cta` is an optional top-level scalar read with the **same three-layer precedence as `projectName`/`projectDescription`** (project private → project → global). When set it is rendered as its own embed paragraph, placed **after the intro block** (pitch → focus → `**<projectName> v<version>**` line) and **immediately before the changelog**, so the audience can act on the release. Markdown link syntax is preserved verbatim. When unset, empty, or the config is malformed/unreadable, the paragraph is simply omitted and the notification still sends — a bad CTA never fails the release.

- **Gitignore:** `.worklog/config.private.yaml` is explicitly gitignored; `.worklog/config.private.yaml.example` provides a placeholder template.
- **Migration:** if you already have `discord.webhook_url` in the global `~/.pi/agent/config.yaml`, you can move it to `.worklog/config.private.yaml` for per-project isolation. The global fallback remains supported.

**Behaviour:**
- Message content: the embed description is composed of paragraphs in this order: (a) the **project elevator pitch** (2–3 sentences, from `projectDescription` or the README/LLM fallback), (b) the **release focus** (1–3 sentences, extracted from the `> **Release focus:** …` marker generated by `generate-changelog.js`), (c) the `**<projectName> v<version>**` line, (d) the **call-to-action** (`cta`, markdown preserved), and (e) the new version's changelog section from `CHANGELOG.md` (sections are `## vX.Y.Z (YYYY-MM-DD)` blocks; the date is read from the section header, falling back to today). Absent pitch/focus/cta paragraphs are omitted. The focus marker line is removed from the changelog body so the text is not duplicated.
- Discord limits: the fully-composed embed description is truncated to ≤ 4096 chars with an ellipsis marker (`truncateForDiscord`).
- Non-blocking: webhook POST uses built-in `fetch` with `AbortSignal.timeout` (default 10 s). Fetch rejection, HTTP error status (incl. 429), timeout, missing/corrupt config, and missing changelog section all log a warning and return a non-failure result — the release exit code is unchanged.
- No new runtime dependencies (Node 18+ built-in `fetch`); no `DISCORD_*` environment variables.
- The webhook URL is a **secret** (contains an auth token) — prefer the global fallback file and never commit it to a repository.

#### Test isolation (mandatory)

The close-work-items unit tests must **never mutate the live worklog**. Root cause
of SA-0MSJ2XMQL006CVQS: `tests/unit/test-close-work-items-after-release.mjs`
called the real `closeWorkItemsAfterRelease('1.0.0'/'1.2.3')` export against the
live worklog, spuriously closing ~360 real work items with "Shipped in v1.0.0"/
"v1.2.3" reasons on every suite run. `closeWorkItemsAfterRelease` therefore
accepts injectable `getCandidateItemsFn`/`runCloseCommand`/`getDescendantsFn`
boundaries; tests must inject fakes (or mock `wl` on PATH) and must never invoke
the close function with the default worklog boundary outside a real, verified
release flow. Because `wl close --force` recursively closes all descendants, a
candidate whose subtree contains a descendant outside the close-candidate set is
**refused** and reported in `refusedItems` rather than swept (AC9/AC10).

### Remediation sweep: test-spuriously-closed work items

If the test-isolation bug ever recurs (work items closed with reason
"Shipped in v1.0.0" or "Shipped in v1.2.3" that never shipped), run the
idempotent sweep helper from the main checkout:

```bash
node ./skill/ship/scripts/remediate-spurious-closes.js
```

The sweep scans every work item, deletes close comments authored by `worklog`
with content exactly `Closed with reason: Shipped in v1.0.0` / `v1.2.3`, and
restores each affected item to `status=completed, stage=in_review` (the valid
status/stage pair for a release-ready item — the worklog rejects
`open`/`in_review`). Legitimate close comments (real versions such as v0.1.11)
are never touched. Re-running after a successful sweep is a no-op.

### LLM caller configuration (SA-0MX10FLAI002LEBE)

Release-time text generation — the Discord **project pitch**
(`generatePitch()` in `discord-notify.js`) and the **release focus**
(`generateReleaseFocus()` in `release/generate-changelog.js`) — both call the
shared, provider-configurable chat-completions client in
`skill/ship/scripts/llm.js`. The same client also backs the player-friendly
description and classifier helpers in `generate-changelog.js`.

The provider is resolved on three axes with the precedence **explicit opts >
environment > DeepSeek default**:

| Axis | Environment variable | Explicit opt | Default |
|------|----------------------|--------------|---------|
| Base URL | `LLM_BASE_URL` | `opts.baseUrl` | `https://api.deepseek.com/chat/completions` |
| Model | `LLM_MODEL` | `opts.model` | `deepseek-chat` |
| API-key env var name | `LLM_API_KEY_ENV` | `opts.apiKeyEnv` | `DEEPSEEK_API_KEY` (default provider) / `LLM_API_KEY` (custom endpoint) |
| Request timeout (ms) | `LLM_TIMEOUT_MS` | `opts.timeoutMs` | `30000` |

With nothing configured the caller behaves exactly as before: it uses the
DeepSeek API and `DEEPSEEK_API_KEY`, and returns `null` (pitch/focus omitted)
when that key is absent.

**Local proxy (`author` model).** Point the caller at the OpenAI-compatible
local proxy and select its `author` model; the proxy is keyless, so no API key
is required:

```bash
LLM_BASE_URL=http://localhost:8000/v1 LLM_MODEL=author \
  /skill:ship release
```

The LAN address used elsewhere in this repo
(`http://192.168.0.199:8000/v1`) is an equally valid `LLM_BASE_URL`. The base
URL is normalised so a `/v1` suffix is joined with `/chat/completions` without
duplicating the segment — `http://localhost:8000/v1` →
`http://localhost:8000/v1/chat/completions`.

**Key handling.** A custom (proxy) endpoint is treated as keyless-capable: the
caller only sends `Authorization: Bearer …` when a key is actually resolved for
the selected provider, so a stale `DEEPSEEK_API_KEY` in the environment is never
forwarded to the proxy. To authenticate a custom endpoint set `LLM_API_KEY` (or
name a different key env var with `LLM_API_KEY_ENV`). For the default DeepSeek
provider the key env var stays `DEEPSEEK_API_KEY` and a missing key still yields
`null` without a network call.

**Graceful degradation is unchanged.** Any HTTP error, network rejection,
timeout, or malformed response still returns `null`; the release always
completes and simply omits the pitch/focus paragraph. No new runtime
dependencies are introduced (Node.js 18+ built-in `fetch`/`AbortSignal`).

## Fallback: Human Release Manager
### Cached test verification at release time

Verifying the full project suite is green before promoting `dev` to `main` is
an **optional pre-release verification step** driven by the
[test skill](../../skill/test/SKILL.md) (`/skill:test` — run → triage → evaluate →
loop until green, quiet pytest contract). Release Managers may invoke it to
confirm the suite is green before merging; the release itself does not
depend on it unless the operator chooses to gate on it.

Repeated full-suite verification at the same HEAD is expensive (minutes per
run). Route release-time test checks through the **cached runner** so
repeat verifications reuse the prior run instead of re-executing (see
`test_cache.py` at the repo root, SA-0MSGN5OJ4002OZKY):

```bash
# Fresh full run (populates the cache)
python3 ../test/scripts/run_tests.py --json

# Subsequent verification at the same state reuses the cache (fast)
python3 ../test/scripts/run_tests.py --json

# Read-only summary query — never executes the suite
python3 ../test/scripts/run_tests.py --summary --suite all

# Force a genuinely fresh run for the final release gate
python3 ../test/scripts/run_tests.py --force --json
```

Cached results are valid for the same git state within the 2-hour TTL; a
changed tree, expired TTL, or corrupt entry always triggers a fresh run.

**Resuming after a hang abort (SA-0MWEURY420040OMD).** The release gate's
full-suite step (`merge-dev-to-main.sh`, `--scope full --strict-git-env`)
runs through the cached runner. A unit-stage hang or abort (exit **124**, a
signal kill, or a non-zero exit with no parsable test result) does **not**
destroy the green entry for the merged tree: the green verdict is preserved
and the abort recorded alongside it. Re-running the release gate against the
unchanged tree (same git state, within the TTL) **resumes green** — it serves
the preserved green entry instead of re-executing `npm --silent test` — while
the `green_preserved_after_abort` notice names the earlier abort so it is
never silently accepted. A red verdict, a changed tree, or an expired TTL
still executes and stores freshly, so a real failure is never masked. Use
`--force` to force a fresh execution regardless of the preserved entry.
This optional release test gate is wired via SA-0MSBXQZCG0078SEW.

See [`docs/dev/release-tests.md`](release-tests.md) for local test commands.

## Preferred execution behaviour (policy)

- Always invoke `run-release.js` for dev→main merges; do not substitute ad-hoc
  git commands. Manual fallback only when the script is missing, fails with
  operator-okayed fallback, or a human explicitly requests it — otherwise
  direct the operator to `docs/dev/release-process.md`.

## Relocated from SKILL.md (SA-0MWY538TB002C3DA)

The 2026-12 size reduction condensed the operational brief. These implementation
details were previously stated only in `SKILL.md` and are preserved here so no
functional instruction is lost.

### Derived version-file regeneration (Release Process step 5)

When `package.json` declares a `scripts.build`, `merge-dev-to-main.sh` runs
`npm run build` on the merged tree and commits the regenerated **tracked** files
with the subject `Regenerate derived version files for v<version>`, so consumer
repos' derived version files (e.g. ContextHub `src/version.ts`) match the bumped
`package.json`. It runs only on a real release (never `--dry-run`), after the
bump and before the tag, and is **non-fatal** (a failed build logs
`Warning: derived version file regeneration failed (continuing with release)`
and the release proceeds). Only already-tracked files are committed (`git add
-u`, so `dist/` droppings are never staged).

**Submodule pointers and pins are restored:** any staged gitlink (index mode
`160000`) is restored to its recorded entry before committing, and any staged
tracked pin file the build rewrote to record the advanced submodule SHA (e.g.
main-street's `configs/engine-pin.json`) is restored with it — so a build that
advances a submodule checkout (main-street's `engine:sync` moving `./core`) can
never bump a pointer or leave a pin that disagrees with the recorded pointer. A
pin the release bumped itself is preserved (the restore returns to `HEAD`), and
the regeneration line names the restored paths. The fatal `assert-build.mjs`
gate (below) is independent: a build *failure* always blocks, while the
non-fatal contract only governs committing regenerated files.

### Close-work-items result detail (Release Process step 11)

- The idempotency boundary defaults to a live `wl comment list`; tests inject a
  fake. An item already carrying `Shipped in v<version>` is reported in
  `alreadyShippedCount`/`alreadyShippedItems`.
- A candidate whose `--force` close would sweep descendants outside the
  candidate set is refused; a descendant held back solely by
  `needsProducerReview=true` is reported with the distinct reason
  `descendant(s) need producer review` rather than the generic collateral list.
- **Fallback cascade:** a candidate whose audit passed but whose subtree still
  holds non-terminal descendants — the case produced when the audit was
  recorded outside the runner via `wl audit-set` — is cascade-closed (each
  descendant set to `completed`/`done` with a comment naming the authorising
  parent and audit timestamp, then the parent). A per-child cascade failure
  leaves that child as collateral so a partial subtree is never force-closed.
- Unclosed items are listed by id in `unclosedCount`/`unclosedItems` and
  `success` is `false`; the summary never claims blanket success. The step stays
  non-blocking.

### Path resolution

Every `$(skill_path ship)/scripts/...` reference resolves at runtime through the
`skill_path` shell shim (installed at `~/.pi/agent/bin/skill_path`). The shim
mirrors the pi `skill_path` tool's search order (`~/.pi/agent/skills/<name>`,
then `<cwd>/.pi/skills/<name>/`) and expands to the absolute skill directory
from any CWD; never use `./scripts/...` or `../` relative paths.
