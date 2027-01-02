# Plan skill — implementation reference

Deep implementation-reference detail relocated from `skill/plan/SKILL.md`
(relocation tracked by SA-0MSLK7SAE0032V9K). The SKILL.md is the agent-facing
operational brief; this document preserves the full implementation reference
for maintainers. Workflow semantics are unchanged.

> **Tool output:** when this reference tells you to read or search context,
> follow the shared [tool-output budget](../../skill/shared/tool-output-budget.md)
> — `jq` over `cat`, capped searches, ~10 KB per result.

## Interview conduct

Interview conduct is defined once in the canonical shared interview skill
(`$(skill_path interview)/SKILL.md`); see
[interview-skill-reference.md](interview-skill-reference.md) for the
maintainer summary. `skill/plan/SKILL.md` § Interview delegates to it and
retains only plan-specific interview inputs (target outcome, definition of
done, constraints, risky assumptions). The shared rules are not restated here.

## plan_helpers.py — full import list

```python
from skill.plan.plan_helpers import (
    make_autoplan_decision,
    resolve_complexity_tier,
    should_request_plan_approval,
    is_effort_risk_computed,
    run_effort_and_risk,
    append_autoplan_decision_comment,
    validate_key_files_format,
    validate_key_files_in_description,
    plan_if_needed,
    check_effort_risk,
    plan_approval_gate,
    DEFAULT_AUTOPLAN_EFFORT_SKIP,
    DEFAULT_AUTOPLAN_RISK_SKIP,
    PLAN_APPROVAL_EFFORT,
    PLAN_APPROVAL_RISK,
)
```

## Original Bundled Resources section (full)

## Bundled Resources

- `plan_helpers.py` — Shared autoplan decision module. Provides the CLI
  entry points `plan-if-needed` and `check-effort-risk` used in the pre-check
  above, plus `plan-approval-gate` for the step-4 approval gate. Can also be
  imported as a Python module by other tools.

  Usage:

  ```bash
  python3 ./plan_helpers.py plan-if-needed <work-item-id>
  python3 ./plan_helpers.py check-effort-risk <work-item-id>
  python3 ./plan_helpers.py plan-approval-gate <work-item-id>
  ```

  Import:

  ```python
  from skill.plan.plan_helpers import (
      make_autoplan_decision,
      resolve_complexity_tier,
      should_request_plan_approval,
      is_effort_risk_computed,
      run_effort_and_risk,
      append_autoplan_decision_comment,
      validate_key_files_format,
      validate_key_files_in_description,
      plan_if_needed,
      check_effort_risk,
      plan_approval_gate,
      DEFAULT_AUTOPLAN_EFFORT_SKIP,
      DEFAULT_AUTOPLAN_RISK_SKIP,
      PLAN_APPROVAL_EFFORT,
      PLAN_APPROVAL_RISK,
  )
  ```

## Plan-approval gate semantics

`should_request_plan_approval(work_item)` implements an **AND** gate: the plan
skill asks the producer to approve a proposed feature plan only when the work
item is both the largest and the highest-risk — effort t-shirt **Extra Large**
(`PLAN_APPROVAL_EFFORT`) **AND** risk **High** or **Severe**
(`PLAN_APPROVAL_RISK`). Every other effort/risk combination proceeds directly
to the automated review stages without an approval pause. Absent effort and/or
risk values, and present-but-unrecognised values (outside the canonical `wl`
effort/risk vocabulary), default conservatively to requesting approval, so a
human checkpoint is never silently skipped. The returned `reason` names both
the effort scale and the risk level that triggered the gate
(SA-0MUYG0HE6001YTEM, SA-0MUIUTJJS008W06Y).

## Pre-completion effort/risk guard (step 8.1)

The plan skill includes a mandatory **pre-completion guard** (SKILL.md step 8.1)
that runs before the **Finishing** step. It verifies that effort and risk
estimates are present on the work item, catching accidental skips of the
mandatory "Calculate Effort and Risk" step (SKILL.md step 8).

- **Invocation:**
  ```bash
  python3 ./plan_helpers.py check-effort-risk <work-item-id>
  ```
  This CLI entry point calls `check_effort_risk()` which in turn invokes
  `run_effort_and_risk()` to produce or retrieve the estimate.
- **Validation:** the output must contain valid `effort.tshirt` and
  `risk.level` values. An `error` key or missing values means the guard
  has failed — the plan is **not complete** and the agent must return to
  step 8.
- **Rationale:** without effort/risk estimates, the plan-approval-gate
  defaults to requesting producer approval (conservative), and downstream
  dispatch logic cannot prioritise or schedule the item correctly.
  This guard was added to prevent the common defect of agents skipping
  step 8 (SA-0MXD6MDZ80052IT4).

## Autoplan effort/risk derivation and unknown fallback

The autoplan pre-check (`run_effort_and_risk` / `make_autoplan_decision`)
never posts the historical hard-coded placeholder payload
(`o=m=p=0`, certainty 100). That payload aggregated into
`Extra Small`/`Low` (0.00h) and made `plan-if-needed` return `skip` for
**every** item — silently skipping planning for epics (SA-0MW0LPXXY0002CQ0).

Instead:

- **Derive from children.** `run_effort_and_risk` fetches the item and its
  children (`wl show <id> --children --json`). Each child with a stored
  `effort` t-shirt label contributes a non-zero WBS row, with hours taken
  from the effort-and-risk thresholds (`Extra Small` 2h, `Small` 14h,
  `Medium` 52h, `Large` 160h, `Extra Large` 240h). Child and item `risk`
  labels are mapped to conservative probability/impact pairs for the risk
  aggregation. When no risk label exists, risk defaults to `Medium` — never a
  confident `Low` — and the assumption is recorded in the estimate output.
- **Stored labels for a childless leaf.** When no child carries an effort
  label, `run_effort_and_risk` falls back to the item's own stored
  `effort`/`risk` labels (for example those written by the plan skill's
  documented step-8 manual override). Both labels must be present and in the
  known vocabulary; the result is returned directly, **without invoking the
  orchestrator** or writing anything, so `check-effort-risk` returns
  `effort.tshirt`/`risk.level` and the step-8.1 guard passes for a leaf item
  (WL-0MXPDWR3A0043QAH). The risk score is the mapped probability×impact
  product (`Low` 1, `Medium` 6, `High` 16, `Severe` 20).
- **Unknown when there are no real inputs.** If no child carries an effort
  label, the item carries no stored labels, or the item cannot be read,
  `run_effort_and_risk` returns `None`
  **without invoking the orchestrator**. `make_autoplan_decision` then returns
  `do_plan=True` / stage `plan_complete`, leaves the item's `effort`/`risk`
  untouched, and posts **no** autoplan-decision comment. No
  `autoplan-decision-hash` marker is written, so a later run can still compute
  a genuine estimate. The observable decision vocabulary stays
  `skip` / `plan` / `error`; `unknown` is expressed as `plan`.
- **Defence in depth.** `orchestrate_estimate.py` refuses an all-zero
  `o=m=p` payload (exit code 6, explicit `error`) before any `wl update`, so a
  zero-derived `Extra Small`/`Low` can never be persisted by any caller.
- **Orchestrator path resolution.** `_resolve_orchestrate_script` resolves
  `effort-and-risk/scripts/orchestrate_estimate.py` from both the source repo
  layout (`<repo>/skill/effort-and-risk/…`) and the installed skills layout
  (`~/.pi/agent/skills/effort-and-risk/…`, plural `skills/`). When neither
  exists it logs a warning and returns `None` rather than crashing.

## Acceptance-criteria source: the AC table

Acceptance criteria are read **table-first**, not parsed out of the description
prose. The plan skill's AC coverage review reads both the parent and each
child through the shared reader
`skill/shared/tree_coverage.py::fetch_acceptance_criteria`, so:

- a **migrated store** is read from the worklog `acceptance_criteria` table
  (`wl ac show <id> --json`) and each criterion arrives as an addressable row
  with `id`, `text`, `position`, `status` (and, for a `modified` row, the
  preserved `original_text` plus its `justification`), marked `source="table"`
  (`AC_SOURCE_TABLE`);
- a store that has **not** run `wl doctor upgrade` has no `ac` command. When
  `wl ac show` is unknown, exits non-zero, returns non-JSON, reports
  `{"success": false}` or returns an empty table, the reader falls back to the
  `## Acceptance Criteria` prose section and marks every row `source="prose"`
  (`AC_SOURCE_PROSE`), with the table-only fields (`id`, `status`,
  `original_text`, `justification`) set to `None`.

The read is **read-only** — the table is never written to from this
repository. The table itself is delivered by the ContextHub dependency
`WL-0MWXBHODR002ZLJG` (Add a table for ACs); the migration plan is tracked by
`SA-0MWXFFD9N0050SP5`.

**Coverage identity.** `compute_coverage` compares table-backed criteria by
row identity when *both* sides are table-backed: a child row sharing the parent
row's stable `id` (or the same verbatim wording, including a `modified` row's
preserved `original_text`) covers it regardless of wording. When either side is
prose, the historical Jaccard similarity comparison over criterion text is used
unchanged.

**Status is advisory** (ContextHub decision Q3). The back-fill leaves 15,172
criteria `unmet`, so **no skill gates closure on AC status**: a parent row whose
status is `met` is never reported as an uncovered gap (status can only remove a
gap), and a `modified` row is reported with its original wording and
justification. The completion test remains the criteria themselves.

## Verifiable acceptance criteria (SA-0MY1K5AP50053DHL)

An acceptance criterion must state an **observable outcome or behaviour** so an
audit can verify it from the delivered code, independent of where the code
happens to live after a refactor. Wording rules (enforced by the plan skill's
hard requirements and review stage 5):

- **Behaviour, not paths.** Never make a bare file path or a
  file-modification list an acceptance criterion — a Key File that ends up
  untouched (or renamed) would otherwise read as a partial criterion. Name the
  file in `**Key Files:**`, state the observable behaviour in the AC.
- **No retired-symbol requirements.** A criterion requiring a named symbol to
  be removed, renamed or present turns false after the next refactor. State the
  behaviour the symbol change delivers (or the absence of the observable
  symptom).
- **No red-first phrasing.** "Every new test fails before implementation" is
  test-first *evidence*, not a post-hoc observable criterion, and cannot be
  observed once the implementation has landed. Record red-first/test-first
  evidence as a work-item comment instead (see the
  [implement reference](implement-skill-reference.md#verifiable-acceptance-criteria-and-red-first-evidence-sa-0my1k5ap50053dhl)).

**Offending examples** (each is flagged by the lint and pinned by
`skill/shared/tests/test_ac_verifiability.py`):

<!-- ac-verifiability-examples:start -->
- `src/scenes/core/enemyFire.ts`
- Every new test fails against the current implementation
- `legacyFireHelper` is removed
<!-- ac-verifiability-examples:end -->

Rewrites that state observable behaviour: "Enemy fire is emitted from the
entity seam when a hostile entity attacks"; "An audit report marks each
criterion met, partial or unmet with file:line evidence"; "Running the CLI
prints a JSON summary of every verdict".

**Lightweight lint (advisory, read-only).**
`skill/shared/ac_verifiability.py` flags the three categories
(`bare-path`, `retired-symbol`, `red-first`) at plan time:

```bash
python3 skill/shared/ac_verifiability.py --work-item-id <id> --json
python3 skill/shared/ac_verifiability.py --description-file <path> --json
python3 skill/shared/ac_verifiability.py --text "<criterion>" --json
```

JSON payload: `success`, `ok`, `source`, `criteria_count`, `count`, and
`findings` (`index`, `text`, `rule`, `reason`). Exit 0 by default (advisory);
`--fail-on-findings` exits 1. The pure API is `lint_acceptance_criterion(text)`
and `lint_acceptance_criteria(texts)`.

## AC coverage review: whole criteria and the mapping convention

`extract_acceptance_criteria` (in `skill/shared/tree_coverage.py`) extracts each
AC **whole**: a hard-wrapped `- ` bullet's continuation lines are joined with a
single space (re-joining a word broken by a trailing hyphen) until the next
blank line, top-level list marker or `##` heading. The coverage review therefore
compares complete criteria, not first physical lines. A child that restates the
full parent criterion — however it is wrapped — produces a high Jaccard score and
lets the review reach `proceed`.

**Mapping convention.** A child AC should restate the parent criterion it
implements in full. A `Covers parent ACn —` prefix alone is not a substitute:
the similarity test compares whole criteria and ignores such prefixes, so
restating only the first line of a wrapped parent AC leaves the criterion
uncovered. See SA-0MUG36DQ2008DH3L.

**Labelled blocks are not criteria.** A bare bold label line inside the AC
section (``**Key Files:**`` — a bold span alone on the line, with no list
marker and no trailing prose) ends AC collection: the open entry is flushed and
the label's bullet list is never collected. The `**Key Files:**` convention puts
a source-file list inside the prose AC section, so without this boundary those
file paths were extracted as criteria and the review reported phantom gaps (and
`apply_coverage_review` created children titled after source files). The rule is
label-agnostic and conservative — a bold-led bullet (`- **Title.** text`) and a
bold span followed by prose stay inside their AC — and a later repeated
`## Acceptance Criteria` heading re-enters the section. See
WL-0MXAXO0PW002E4NT.

## AC coverage review: triage-generated children are excluded

The AC coverage review (`run_coverage_review` / `apply_coverage_review` in
`skill/shared/tree_coverage.py`) compares a parent's acceptance criteria (ACs)
against the ACs of its direct children. Direct children that were auto-created
by the **triage** skill are excluded from that comparison.

**Marker.** The marker is the `test-failure` **tag** set by
`skill/triage/scripts/check_or_create.py` (`--tags test-failure`). The
`[test-failure]` title prefix is not the marker, and neither is the child's
status.

**Behaviour.**

- A triage-generated child is not passed to `compute_coverage`; coverage is
  computed from the remaining (evaluated) children only.
- Excluded children stay visible for the audit trail: they are listed in
  `child_summary` with `excluded: true` (and `ac_count: 0`) and in the
  top-level `excluded_children` list (`id` / `title` / `reason`).
- When **every** direct child is excluded there is no decomposition left to
  check, so coverage is vacuously complete and the review recommends
  `proceed` — the same outcome as a parent with no children. This is what
  lets a parent whose only children are reparented triage items reach
  `stage: plan_complete`.
- Tag-less children keep today's behaviour exactly: the same Jaccard
  thresholds (0.4 coverage, 0.2 auto-close floor) and the same `stop`
  semantics, so genuine decompositions stay gated.
- **Closed children.** A child is exempt only when it also carries the
  `test-failure` tag. A closed tag-less feature child still takes part in the
  comparison, so closing an uncovered feature child cannot weaken the gate.

**Rationale.** Triage children are incident fixes re-parented onto the item
that owns the flake (the documented triage practice). Their ACs come from a
boilerplate `[test-failure]` template ("the test passes on latest `dev`",
"all related documentation is updated", "full project test suite passes") and
are not a decomposition of the parent's ACs. Comparing them against the
parent made the coverage review return `stop`, so the item could never reach
`plan_complete` (observed on AH-0MVWCFS7K000RIWI). Treating the
`test-failure` tag as a non-decomposition marker fixes the false block while
leaving the gate intact for real feature decompositions
(AH-0MVWNR4XF007FX5T).

## AC coverage review: a pure gate (the stage advance is last)

`apply_coverage_review` is a **pure gate**. On every verdict path (`proceed`,
`auto_close`, `stop`) it records the verdict in its result dict and the coverage
comment and performs **no stage write** — the `target_stage` parameter and the
`advanced` result key are gone. A coverage verdict can therefore no longer mark
a plan `plan_complete` before its children, estimates and plan comment exist
(SA-0MXN5Y46N007SN78).

The calling skill reads `result["action"]` and advances the stage itself, as the
session's **last** work-item mutation:

- **plan** — coverage gate → children (`wl create`, `wl dep add`) → effort/risk
  (`check-effort-risk`, step 8, guarded by 8.1) → "Planning Complete" comment →
  `plan_complete` advance (Finishing). Step 7 no longer advances.
- **intake** — coverage gate (step 9) → effort/risk (step 10) → autoplan
  pre-check (step 11) → `intake_complete` advance (step 12 Finishing), only when
  the pre-check returned `unchanged`; the `skip` path advances to
  `plan_complete` itself.

The rule is pinned by regression tests: the gate makes no stage write on any
path (`skill/shared/tests/test_tree_coverage.py`), and the doc ordering —
children, estimates and the "Planning Complete" comment all before the last
stage write, with no mutation after it — is asserted by
`tests/test_plan_stage_advance_last.py`. A stage write at the gate, or a comment
or estimate after the advance, fails that check.

## Appendix: Clarifying questions & answers (must include)

Every planning session must produce an auditable Appendix of questions asked and answers received, appended to the plan content in the parent work item (description or comment).

Required per entry:

- Question text exactly as asked.
- Answer provided, the answering party, and supporting evidence (work-item id, file path, PR link).
- If the answer changed, record prior answers and mark the final accepted answer.
- If the question led to discussion/research, include a concise summary (1-6 sentences) with links to artifacts.

Behavior:

- Append the complete Appendix to any temporary draft file and include it in the parent work item.
- Idempotence: re-running must not create duplicate entries — append revision notes instead.
- Open questions must be labelled "OPEN QUESTION" with context (directed to whom and why it matters).
- Privacy: only record authorized participants' information; redact inadvertent secrets.
- Traceability: each entry should be linkable from the work item.

**Example format:**

- Q: "Should feature X be behind a feature flag?" Answer (product): "Yes, gradual rollout". Final: yes.
- Q: "Can we reuse library Y?" Answer (eng): "Partially; requires adapter." Research: reviewed `libs/y` and PR #88.

## Plan record: name the documentation surfaces

The intake template always adds the boilerplate criterion *"All related
documentation is updated to reflect the changes, including code comments,
README, and any relevant wiki or docs site entries."* (see
[intake-skill-reference.md](intake-skill-reference.md#finishing-output-template-full)).
Most repositories have no wiki vault and no published docs site, so that
wording is vacuous unless the plan record says what *does* count.

When a plan (or a downstream docs child) inherits that criterion, the plan
record must name the actual documentation surfaces explicitly. In this
repository they are:

- `docs/` — including `docs/dev/` — for developer and maintainer references;
- `README.md` for user-facing orientation;
- `AGENTS_GLOBAL.md` (installed as `~/.pi/agent/AGENTS.md`) for agent
  guidance.

There is **no** published docs site and **no** wiki vault, so the sweep for
remaining references runs over `docs/`, `README.md` and `AGENTS_GLOBAL.md`.
Recording this in the plan (the item's `## Plan` section, or a plan-record
comment on the parent) prevents a later audit from reading the boilerplate as
an unaddressed requirement (SA-0MWRSDFRL001MBVT).

## Status lifecycle detail

The claim-first and release-on-terminal discipline relocated from
`skill/plan/SKILL.md`. Plan claims **without** an `assignee`, so it never sets a
scheduling hold; terminal transitions release any claim the item already carried
(the agent's workflow step-1 pre-claim), because `StatusLifecycle.update_status`
enforces the [assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)
for direct durable writes as well as for the context manager.

**Invariant:** actively worked ⇒ `in_progress`; release to `open` only at true
handoff. No agent process may mutate a work item (create children, update
description, wire deps, add completion comments) while it is `open`. Guard with
`StatusLifecycle.require_claimed(<id>)` before any mutation and re-claim an
in-session resume with `StatusLifecycle.ensure_claimed(<id>)`.

Terminal transitions:

- **On completion:** `StatusLifecycle.update_status(<work-item-id>, "open", stage="plan_complete")`.
- **Pausing for producer input (genuine producer decisions only):** release to
  `open` and mark needs-producer-review with `wl reviewed <work-item-id> true`.
  **Handoff-only:** release only when the session genuinely ends and waits for an
  open-ended producer reply with no in-session resume. An in-session resume
  (interactive approval pane) keeps the item `in_progress`; a downtime run with
  no interactive approver must hold `in_progress` or abort cleanly — never
  release to `open` mid-run (the `open` window caused duplicate dispatch).
- **On error/abort:** `StatusLifecycle.update_status(<work-item-id>, "open")` plus
  a comment describing the failure.

**Resume re-claim (in-session approval):** when a paused run resumes after
producer approval in the same session, call `StatusLifecycle.ensure_claimed(<id>)`
(idempotent re-claim) then `StatusLifecycle.require_claimed(<id>)` (guard, fails
closed if still open) before any work-bearing step. The item must be
`in_progress` continuously from approval through completion — never `open` in
that window. Never leave an item `in_progress` when control returns to the
operator: an orphaned `in_progress` item is invisible to `wl next` and blocks
downstream work.

## Duplicate-work detection procedure

Applied while fetching/summarising, during child decomposition (Process step 0)
and during the automated review. It prevents redundant work by comparing the
current item (or a prospective child) against existing work:

1. **Search:** `wl search <keywords> --json` with 3–6 keywords from the item's
   title/description. For a child, search that child's title/ACs independently.
2. **Review:** read each candidate's description and acceptance criteria.
3. **Compare ACs** — are all ACs of the current item/child fully satisfied by the
   existing item?
   - **Yes (full duplicate):** close the item/child through the ContextHub
     canonical duplicate-closure primitive (`WL-0MY632WG50089I1A`) and a comment
     naming the covering item; **pending** until the primitive lands, the
     documented fallback is `wl close <id> --reason "Duplicate of
     <existing-item-id>: work already completed" --json` (see the [canonical
     duplicate-closure guidance](intake-skill-reference.md#canonical-duplicate-closure)).
   - **No (partial overlap):** rewrite the description and ACs to address only
     the differences/gaps, comment the rewrite, and link the items as related.
   - **No (no overlap):** proceed normally with a note that the duplicate check
     ran.
4. **Idempotence:** re-running produces the same result; never re-close or
   re-rewrite an already-handled item.

## SKILL.md size-reduction report (SA-0MWY53ENB009QBHL)

Parent epic: SA-0MWXB2WIY007JGC5. This child reduced
`skill/plan/SKILL.md` without removing functional instructions; the operational
contract now delegates relocated detail to this reference.

| Measure | Value |
|---|---|
| Original size | 30,918 bytes (30.2 KB) |
| New size | 17,992 bytes (17.6 KB) |
| Reduction | 12,926 bytes (**41.8%**) |
| Target | <18 KB — met |

**Sections removed or extracted** (all detail preserved in this document or the
shared skills):

- `## Automated review on existing content (auto-complete path)` — removed; its
  six review stages were a duplicate of Process step 6 and are now referenced
  from the Pre-check skip path.
- Appendix full contract and example — condensed in `SKILL.md`; the full text
  lives in this document (see Appendix section).
- Verbose status-lifecycle semantics — condensed; full text in
  [Status lifecycle detail](#status-lifecycle-detail).
- Duplicate-work detection step-by-step — condensed; full text in
  [Duplicate-work detection procedure](#duplicate-work-detection-procedure).
- Plan-approval gate, autoplan unknown-fallback, AC source/coverage and
  `plan_helpers.py` import detail — condensed with pointers to the matching
  sections above.
- Work-item ID references in `SKILL.md`: **0** (none remained to strip).

**Evidence no functional instruction was lost.** Every process step, gate,
command, invariant and required phrase is retained; the full project test suite
(including the plan contract tests, shared interview/routine-handoff tests,
background-job, boilerplate, tool-output-budget and AC-table doc-contract
suites) passes, and the skill-linter reports no findings for the file.
