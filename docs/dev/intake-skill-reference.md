# Intake skill — implementation reference

Deep implementation-reference detail relocated from `skill/intake/SKILL.md`
(relocation tracked by SA-0MSLK7SAE0032V9K). The SKILL.md is the agent-facing
operational brief; this document preserves the full implementation reference
for maintainers. Workflow semantics are unchanged.

## Interview conduct

Interview conduct is defined once in the canonical shared interview skill
(`$(skill_path interview)/SKILL.md`); see
[interview-skill-reference.md](interview-skill-reference.md) for the
maintainer summary. `skill/intake/SKILL.md` § Interview delegates to it and
retains only intake-specific interview inputs (seed context; per-feature
user/stakeholder, problem, and measurable outcome). The shared rules are not
restated here.

## Worklog resolution

`intake.py` routes every `wl` call through the shared `run_wl` helper
(`../shared/status_lifecycle.py`), which injects `--worklog-dir` with this
precedence:

1. **Explicit `--worklog-dir` value** (from a CLI flag / caller)
2. **Prefix-to-sibling scan** — the work-item id prefix (e.g. `OSL`) is matched
   against sibling projects' `config.yaml` so a non-SorraAgents item resolves
   to its own worklog store even when the harness cwd is the framework repo
3. **cwd chain** — `<cwd>/.worklog`, git root, nearest initialized ancestor
4. **No flag** — `wl` resolves from cwd (failures surface real error detail)

The script resolves the correct worklog store regardless of the directory it
is invoked from. See `docs/dev/worklog-sync.md` for the shared resolution
order and `wl sync` failure modes.

## Issue type decision guide (full)

**Issue type decision guide** — use these rules to assign the correct `issueType`:

| Type     | Use when… | Do NOT use when… | Examples |
|----------|-----------|-------------------|----------|
| `bug`    | Something is currently **incorrect or broken** and needs fixing. The change corrects existing wrong behavior. | The work adds new behavior or capability. | Fixing a crash, correcting a wrong calculation, patching a security vulnerability, handling an edge case that causes incorrect output. |
| `feature` | The work **adds new capability or functionality** that did not exist before. It introduces net-new behavior. | The work only fixes something that is already broken. | New API endpoint, new UI component, new integration, new command/flag. |
| `chore`  | The work **does not change code behavior** — it is maintenance or housekeeping. This includes changes to configuration, CI, documentation, dependencies, or formatting. | The work changes how the application behaves. | Dependency updates, CI configuration changes, documentation updates, code formatting, license files, build script tweaks. |
| `task`   | The work is general-purpose and does not fit cleanly into the other categories. | The work clearly fixes a bug, adds a feature, or is pure maintenance. | Writing tests, refactoring, performance profiling, investigation, benchmarking. |
| `epic`   | The work is **large in scope** and must be decomposed into multiple subtasks. Typically an epic is itself a feature or bug fix. | The work is small enough to complete in a single iteration. | Large feature spanning multiple services, major refactor across the codebase, migration from one technology to another. |

**Decision procedure** — when uncertain, ask:
1. *Is something currently broken or incorrect?* → `bug`
2. *Does this add net-new behavior/capability?* → `feature`
3. *Does this change NO code behavior (docs, CI, deps, formatting)?* → `chore`
4. *Is this general-purpose work (tests, refactoring, investigation)?* → `task`
5. *Is this large enough to need subtasks?* → `epic` (with children)

## Priority classification guide (full)

**Priority classification guide** — use these rules to assign the correct `priority` (consulted only when the operator has not supplied an explicit priority value via `--priority` or similar flag):

| Priority  | Use when… | Do NOT use when… | Examples |
|-----------|-----------|-------------------|----------|
| `critical` | Security vulnerabilities, data loss, broken builds, or blocking the release pipeline | The issue is not blocking or does not involve data security/integrity | Patching a CVE, fixing CI pipeline failure, recovering from data corruption |
| `high`    | Major features, important bugs, or anything blocking other work | The work is not urgent or blocking | Shipping a major feature, fixing a significant user-facing bug |
| `medium`  | Default priority for standard features, enhancements, or non-blocking bugs | The issue is critical/high urgency or trivial | Regular feature development, minor bug fixes, improvements |
| `low`     | Polish, minor optimizations, nice-to-have improvements | The issue affects functionality or user experience | Cosmetic fixes, minor refactoring, documentation polish |

**Decision procedure** — when priority is not specified by the operator, ask:
1. *Does this involve security, data loss, or a broken build/release pipeline?* → `critical`
2. *Is this a major feature, important bug, or is it blocking other work?* → `high`
3. *Is this trivial polish or a nice-to-have with no functional impact?* → `low`
4. *Otherwise?* → `medium` (default for standard work)

> **Precedence rule:** Operator-specified priority (via `--priority` flag or explicit directive) always takes absolute precedence over classification. Classification is a fallback only.

## Autoplan pre-check (closing step)

Intake's closing sequence applies the same effort/risk pre-check the plan skill
uses, so an item that does not need planning is advanced to `plan_complete` at
the end of intake instead of being left at `intake_complete` for a separate
`/skill:plan` session that would only rubber-stamp it
(SA-0MWXJWZ3T0062HBI).

**Placement.** The step runs *after* the effort/risk estimate (step 10) and
*before* the finishing step, via
`intake.py autoplan <work-item-id>`. The estimate is therefore already stored
on the item, and the pre-check reuses it rather than re-estimating.

**Single-sourced decision logic (no extraction).** `intake.py` consumes the
canonical `plan_if_needed` from `skill/plan/plan_helpers.py`, loading that file
by path (cached in `sys.modules` as `intake_canonical_plan_helpers`) rather
than via `import plan.plan_helpers`. The path load is deliberate: the
repository root ships its own `plan/` package (`detection.py`, `wl_adapter.py`),
so which `plan` wins depends on `sys.path` ordering — the full test suite puts
the repo root first, the changed-scope gate puts the skills root first, and an
installed skills tree has no repo-root `plan/` at all. Loading the single
canonical file is deterministic in every layout and still executes the plan
skill's own module. Extraction of the decision core into `skill/shared/` was
considered and rejected: `plan` never imports `intake`, so there is no cycle,
and reuse keeps the threshold constants (`DEFAULT_AUTOPLAN_EFFORT_SKIP` =
`{Extra Small, Small}`, `DEFAULT_AUTOPLAN_RISK_SKIP` = `{Low}`), the
unknown→plan fallback and the existing plan CLI/tests untouched. Duplicating
the thresholds in intake is forbidden — tests pin the loaded module to
`skill/plan/plan_helpers.py` and assert the threshold sets come from it.

**Helper availability.** If the canonical module cannot be loaded (damaged
install), `intake.py` logs the failure and the pre-check degrades to the
`error` decision — planning still runs, and intake's `start`/`finish`/`abort`
commands keep working.

**Decision handling.**

| Helper decision | Intake action | Stage after the step |
|---|---|---|
| `skip` (effort ≤ Small **and** risk `Low`) | decision comment, **then** `StatusLifecycle.update_status(id, "open", stage="plan_complete", assignee="")` | `plan_complete` |
| `plan` (above threshold) | comment only | `intake_complete` (unchanged) |
| `error` / unknown effort-risk / helper exception | comment only | `intake_complete` (unchanged) |

**Fail-safe rule.** Any outcome other than an explicit `skip` leaves the stage
at `intake_complete`, so planning still runs. An unreadable work item
(`wl show` failure) is never mutated, and an unrecognised stage value is
reported as `no_op` rather than guessed at.

**Idempotence rule.** The current stage is ranked against the stage
progression (`idea` → `intake_complete` → `plan_complete` → `in_review` →
`done`); at `plan_complete` or later the command returns `no_op` without
calling the helper or writing anything, so re-running intake can never regress
a stage. The decision comment carries a deterministic
`intake-autoplan-decision:<hash>` marker, so re-runs post at most one comment
per distinct decision.

**Assignee release.** The skip path is a direct durable
`StatusLifecycle.update_status(..., assignee="")` write (not a context-manager
exit), so the release is explicit — per the
[assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant).

**Ordering (advance last).** On the `skip` path the decision comment is posted
**before** the terminal `plan_complete` advance, so the advance is the last
`wl` mutation of the autoplan flow (SA-0MXN5YBS900141B0). A failed advance is
therefore retryable on re-run: the decision comment's marker stops it being
duplicated, and the advance is attempted again. `intake_complete` itself means
"brief complete" — the effort_and_risk estimator's precondition
(SA-0MMRKK51Y17XTWH6), not a completion claim.

## Refactor marker preservation

When `intake.py finish <id> --description-file <draft>` applies an intake draft,
it first reads the item with `wl show <id> --json`. For a refactor-created item
(the `Refactor` tag is present or the description already carries a marker), the
documented marker lines — `Refactor-Finding-Key:`, `Refactor-Fingerprint:` and
`Refactor-Affected-Lines:` — are extracted from the current description
(line-start only, document order, de-duplicated) and merged into the draft
before writing a temporary file that is passed to
`_run_wl_update_description`. `merge_markers_into_draft` places them below the
draft's first leading heading, or at the very top when there is no heading, and
inserts only markers absent from the draft so repeated finishes are idempotent.
Non-refactor items are applied byte-for-byte untouched; a failed `wl show`
fails closed to "no markers" and applies the draft unchanged. Markers are
preserved verbatim and never synthesised or resurrected, and the marker format
is unchanged (`skill/refactor/workitem_creation.py`).

When markers **are** lost anyway — a draft rewritten before preservation was
introduced, for example — the refactor duplicate guard still suppresses a
repeat filing: the identity lookup is delegated to the shared identity-aware
filing helper (`skill/shared/finding_filing.py::find_existing_finding` — the
single filing entry point for generated findings, SA-0MYASQLQF008GR9L, whose
identity is **line-free** — a rule/smell code plus a repo-relative path, never
a line number, absolute path or worktree prefix — and whose legacy fallback
reconstructs the item's `<code>:<path>` identity from the
structured fields, the `## Code Smell:` heading or the
`Refactor: <smell> in <path>` title and matches **exactly** (never by
substring, fail-open). The legacy parser itself lives in
`skill/refactor/workitem_creation.py::parse_legacy_item_identity` (shared with
`scripts/consolidate_duplicates.py`, SA-0MWLLKNJU0015592) and is passed to the
helper. Intake never needs to synthesise a marker to keep the guard working.

## Canonical duplicate closure

Duplicate work items must be closed through the ContextHub canonical
duplicate-closure primitive — `WL-0MY632WG50089I1A` ("Worklog: canonical
duplicate closure soft-deletes the duplicate and records the canonical link")
— rather than a plain `wl close --reason "Duplicate of <id>"`. A plain close
marks the duplicate `completed`/`done` but leaves the record live in
`wl list`, `wl search`, duplicate-work checks and stats: it counts as
completed work, later duplicate searches can match the stale record instead
of the canonical item, and the twin keeps re-appearing (the 2026-12-27
cleanup deleted 103 completed-as-duplicate records by hand). The canonical
primitive soft-deletes the duplicate with a `deleteReason` naming the
canonical id, excludes it from default list/search views, keeps it
inspectable (`wl show` reports deleted + `Duplicate of <canonical>`) and is
reversible via `wl undelete`; the canonical item itself is never mutated.

**Pending:** the primitive is not yet available (`WL-0MY632WG50089I1A` is
`open` / `plan_complete`). Until it lands, the documented fallback is the
legacy path `wl close <id> --reason "Duplicate of
<existing-item-id>: work already completed" --json`. The intake, plan,
triage and refactor skills reference this section as the canonical
duplicate-closure guidance; when the primitive ships, only the fallback
notes here and in those skills need updating.

## Finishing output template (full)

# Objective

  Headline summary of the issue

# Acceptance Criteria

  Complete list of measurable acceptance criteria. If any are not measurable, add a clarifying question to the Appendix and mark as "TBD pending clarification".

  Always include:

- At least one criterion related to testing and validation.
- "All related documentation is updated to reflect the changes, including code comments, README, and any relevant wiki or docs site entries."
- "Full project test suite must pass with the new changes."

  > **Note:** CHANGELOG.md is **excluded** from this list. It is managed automatically by the ship skill's release pipeline (`../ship/scripts/release/generate-changelog.js`). Implementing agents should not manually update CHANGELOG.md.

  Do not include CI/CD pipeline tests.

# Effort and Risk

  T-shirt sizing and one-line description of the biggest risks
```

- Finish with "This completes the Intake process for <work-item-id> <work-item-title>"

