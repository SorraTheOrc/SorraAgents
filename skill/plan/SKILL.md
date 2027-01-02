---
name: plan
description: "Decompose a work item into features and implementation tasks; auto-skip small items. Use when planning work."
---

# Plan Skill

Decompose a Worklog epic (or other work item) into **features** and
**implementation tasks**, with a built-in effort/risk pre-check that skips
planning for small items. This brief is the agent-facing operational contract;
relocated implementation detail lives in the
[plan skill reference](../../docs/dev/plan-skill-reference.md).

## Inputs

- The supplied `<work-item-id>` is the item to plan; if invalid
  (`<prefix>-<hash>`), ask. Optional freeform args may guide it.

## Results and Outputs

- Each parent/epic decomposes into child feature items.
- Idempotent: reuse existing children, augment, never duplicate.

## Hard requirements

- Use **Acceptance Criteria** as the canonical term; **Success Criteria** is an accepted synonym for legacy references.
- **Verifiable acceptance criteria**: state an observable outcome or behaviour — never a bare file path or file-modification list, never a retired-symbol requirement, and never "test fails before implementation" phrasing (record red-first/test-first evidence as a work-item comment). Run the AC lint before finishing: `python3 $(skill_path shared)/ac_verifiability.py --work-item-id <work-item-id> --json` (advisory) and reword flagged rows. Full rules: [reference](../../docs/dev/plan-skill-reference.md#verifiable-acceptance-criteria-sa-0my1k5ap50053dhl).
- Do not create a work item for the planning process itself.
- Each feature must be deliverable as a minimal end-to-end slice (code, tests, docs, infra, observability).
- Identify existing implementations that can be reused.
- Follow the shared [interview conduct contract](../interview/SKILL.md) for all interview behaviour.
- Do not invent requirements, dates, or owners — propose options and confirm.
- Respect `.gitignore` and agent ignore rules.
- **Test-first ordering**: create test/verification work items before implementation work items.
- **Vertical slice phasing**: each phase cuts through ALL layers end-to-end; between phases review and update next items' descriptions.
- When recommending next steps, the first must progress to the next process step with a summary.

## Background jobs

If planning launches a long-running background process, follow the shared
[background job etiquette](../shared/background-job-etiquette.md): launch →
prepare other work → **one completion-aware wait** via `../shared/wait_for_job.py`
→ collect. Fixed-length `sleep N` polling is deprecated.

## Status lifecycle (first action)

Claim with `StatusLifecycle.update_status(<work-item-id>, "in_progress")` — plan
claims **with no assignee**, so it never sets a scheduling hold; terminal
transitions release any pre-existing claim (the agent's step-1 pre-claim) per the
[assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant).

**`startOn` is not a parking mechanism.** A session must not set `startOn`
except for a real, time-based dependency, and must record its clearing condition
(`startOn clearing condition: <text>`) in a comment when it does; clear it the
moment the condition is met. Sequencing dependencies belong in `wl dep` /
`--parent`. See
[startOn: real time-based dependencies only](../../AGENTS_GLOBAL.md#starton-real-time-based-dependencies-only).

**Invariant: actively worked ⇒ `in_progress`; release to `open` only at true
handoff.** Guard mutations with `StatusLifecycle.require_claimed(<id>)`; re-claim
on resume with `StatusLifecycle.ensure_claimed(<id>)`.

- **On completion:** `StatusLifecycle.update_status(<work-item-id>, "open", stage="plan_complete")`
- **Pausing for producer input (genuine decisions only):** release to `open` and `wl reviewed <work-item-id> true` for a decision the producer alone can make (per the [interview contract](../interview/SKILL.md#4-producer-review-handoff)); routine questions go in the Appendix and the run continues. **Handoff-only:** do not release when an in-session resume is expected; a downtime run with no approver must **hold `in_progress` or abort — never release to `open` mid-run**.
- **On error/abort:** `StatusLifecycle.update_status(<work-item-id>, "open")` + a failure comment.

On in-session approval resume, `ensure_claimed` then `require_claimed` before any
work-bearing step; never leave an item `in_progress` when control returns to the
operator. Full semantics: [reference](../../docs/dev/plan-skill-reference.md#status-lifecycle-detail).

## Seed context

- Read `docs/` (excluding `docs/dev`), `README.md`, and other high-level files.
- `wl show <work-item-id> --json` — description and referenced artifacts are authoritative seed intent.
- Read any PRD referenced here or in parent items; if `wl` is unavailable, fail fast and ask for a valid id.
- Prepend a short "Seed Context" block (title, type, tags, description) to the interview.

## Pre-check: Effort/Risk Threshold (must do before Process step 1)

Check whether the item is small enough that planning can be skipped, using the
shared [plan_helpers.py](plan_helpers.py) decision logic.

1. Run from the skill directory:
   ```bash
   python3 ./plan_helpers.py plan-if-needed <work-item-id>
   ```
2. Parse the JSON. Keys: `target_id`, `decision` (`skip` | `plan` | `error`),
   `effort`, `risk`, `error`. **Unknown estimates fall back to full planning**:
   with no real inputs the pre-check returns `decision: "plan"` and leaves the
   item's `effort`/`risk` unchanged. (Full derivation rules:
   [reference — autoplan](../../docs/dev/plan-skill-reference.md#autoplan-effortrisk-derivation-and-unknown-fallback).)
3. Act on the decision:
   - **If `decision == "skip"`**: the item is small enough to implement
     directly. Run the **automated review stages** (defined under **Process
     step 6**) against the **existing content** (description and any existing
     children), conservatively fixing only clearly-needed, unambiguous gaps.
     Output a summary of what each stage checked/found, then record a summary
     comment and advance the stage **last**:
     ```bash
     wl comment add <work-item-id> --author "plan" --comment "Auto-plan completed with review: effort and risk below threshold. Review summary: [what each stage checked and any changes]" --json
     ```
     ```python
     StatusLifecycle.update_status(work_item_id, "open", stage="plan_complete")
     ```
   - **If `decision == "error"`** (could not fetch; NO writes made) or **the CLI
     fails** (non-zero exit, invalid JSON): default to full planning and log a warning.
   - **If `decision == "plan"`**: proceed to the Process steps.
4. **Idempotence**: stage already `plan_complete` or later → pre-check returns
   `decision: "skip"` with the existing stage preserved.

## Plan-approval gate (Process step 4)

```bash
python3 ./plan_helpers.py plan-approval-gate <work-item-id>
```

Keys: `request_approval` (`true`/`false`) and `reason`. Approval is requested
only for effort **Extra Large** **AND** risk **High or Severe**; absent or
unrecognised values default to requesting approval. On `true`, present the plan
and iterate (accept/edit/reorder/split/merge) until approved, stating the reason;
on `false`, proceed to steps 5-6. Semantics:
[reference](../../docs/dev/plan-skill-reference.md#plan-approval-gate-semantics).

## Process (must follow)

0. Tree iteration (when children exist)

   Iterate the whole subtree **before** any other processing:

   - Fetch direct children `wl list --parent <work-item-id> --json` (`wl show --children` = all descendants); order by `wl dep list <id> --json`; recurse in dependency order.
   - Run `python3 ./tree_coverage.py run-coverage-review <work-item-id>` (or `run_coverage_review(<id>)`). `stop` → comment the conflicts, leave `open`; `auto_close` → apply + comment; `proceed` → Step 1.
   - Idempotent: no duplicate children/comments.

1. Evaluate whether planning is required (agent responsibility)

   Before the full interview, assess whether the item already has a sufficient plan:
   - `stage` is `plan_complete` or later → no-op skip.
   - Not an `epic` and the description has measurable ACs and a minimal implementation sketch → mark complete.
   - Existing children already cover the scope → skip.
   - A concise plan block exists → treat as sufficient.

   If planning is not needed:
   - `wl comment add <work-item-id> --author Map --comment "Plan auto-complete: sufficiently sized/defined for direct implementation." --json`
   - then advance the stage **last**: `StatusLifecycle.update_status(<work-item-id>, "open", stage="plan_complete")`

   When borderline, err toward auto-complete. Ask only when decomposition is clearly needed.

2. Fetch & summarise (agent responsibility)

   - Run `wl show <work-item-id> --json`; summarise title, type, headline, existing children, plan info.
   - Validate readiness by `stage`: `intake_complete` → ready for planning; `plan_complete` or later → skip, record a no-op comment; other → apply Step 1 heuristics before asking. Only ask the operator when heuristics cannot determine.
   - Read any linked PRD for key details.
   - **Duplicate-work detection** (also during Step 0 and review): search
     `wl search <keywords> --json` with 3–6 title/description keywords, read
     candidates' description + ACs, then: full duplicate (all ACs met) → close via
     the ContextHub canonical duplicate-closure primitive (`WL-0MY632WG50089I1A`)
     + comment; **pending** until it lands, the fallback is `wl close
     <id> --reason "Duplicate of <existing-item-id>: work already completed"
     --json` (see the [canonical duplicate-closure
     guidance](../../docs/dev/intake-skill-reference.md#canonical-duplicate-closure));
     partial overlap → rewrite description/ACs to the gaps + comment +
     link; no overlap → proceed with a note. Idempotent. Full procedure:
     [reference — duplicate-work detection](../../docs/dev/plan-skill-reference.md#duplicate-work-detection-procedure).

3. Interview

   Follow the shared [interview conduct contract](../interview/SKILL.md) for all
   interview behaviour (≤ 3 high-signal questions per iteration, multiple-choice
   preferred, explicit preferred-option recommendation, `wl reviewed` handoff,
   idempotent Appendix recording).

   **Plan-specific inputs:** review existing Appendix entries first, then capture
   per feature **Target outcome**, **Definition of done** (pass/fail + automated
   tests), **Constraints** (performance, compatibility, rollout, timeline) and
   **Risky assumptions**.

   **Producer review:** hand off only for a **genuine** producer decision (per the
   [interview contract](../interview/SKILL.md)); routine questions resolved by repo
   research or a documented assumption go in the Appendix. **Handoff-only:** release
   to `open` only when the session ends awaiting an open-ended reply; if it resumes
   in-session, hold `in_progress`. A downtime run with no approver must hold or abort.

4. Propose feature plan (agent responsibility + user confirmation)

   Produce a draft plan (guide: 3-12 features). Each feature: **Short Title**
   (≤7 words) | **Summary** | **Acceptance Criteria** (2-6 measurable bullets) |
   **Minimal Implementation** (2-6 bullets, smallest end-to-end slice) |
   **Prototype/Experiment** (optional; success thresholds) | **Dependencies** |
   **Deliverables**.

   - **Test-first ordering**: test/verification features before implementation features.
   - **Approval gate**: run the approval-gate check first (see **Plan-approval gate**).
     When approval is requested, state the reason and iterate until approved; otherwise
     proceed directly to steps 5-6. On any approval resume, re-claim first
     (`ensure_claimed` + `require_claimed`) before steps 5-7.

5. Verify vertical slice phasing (agent responsibility)

   Ensure each phase is a vertical slice through ALL layers (code, tests, docs,
   infra, observability). If a phase is horizontal, ask the user to refactor. If
   the item is small enough to not require phasing, document the decision and
   proceed.

6. Automated review stages (must follow; no human intervention required)

   After approval, run six review iterations sequentially. Each review MUST
   provide a new draft if changes are recommended, then output exactly:
   "Finished <Stage Name> review: <brief notes of improvements>". Improvements
   are conservative and scoped; if a change could alter intent, do NOT apply it —
   record an Open Question and continue.

   1. **Requirements & AC alignment review** — verify each feature's ACs match its requirements/use cases; every AC traces back; flag missing/contradictory/invented ACs; add only where intent is clear.
   2. **Completeness review** — every feature has all required fields; validate ``**Key Files:**`` (`validate_key_files_format()`: syntactic validity, completeness, accuracy); reflect corrections.
   3. **Sequencing & dependencies review** — dependencies coherent and actionable; ensure test tasks appear before implementation tasks.
   4. **Scope sizing review** — features sized as deliverable increments.
   5. **Acceptance & testability review** — ACs pass/fail and testable. Run the advisory AC lint (`python3 $(skill_path shared)/ac_verifiability.py --work-item-id <work-item-id> --json`) and reword rows flagged as `bare-path`, `retired-symbol` or `red-first` into observable behavioural criteria.
   6. **Polish & handoff review** — plan copy-pasteable and easy to execute.

   **AC coverage review (final step — verdict-only gate):**

   ```python
   from skill.shared.tree_coverage import apply_coverage_review
   result = apply_coverage_review(<work-item-id>)
   ```

   The gate **never advances the stage** (no `target_stage`, no `advanced`
   key). It records its verdict in `result["action"]` and the coverage comment:

   - `proceed` → parent ACs covered; continue to Step 7.
   - `auto_close` → unambiguous gaps were closed by covering children; a comment records what was auto-closed; continue to Step 7.
   - `stop` → unresolvable conflicts; leave `open` with a comment naming the conflicts and uncovered ACs. Do not advance the stage.

   The stage advance is deferred to the **last** work-item mutation of the
   session (Finishing), after children, effort/risk and the "Planning Complete"
   comment. A stage write here would mark the plan complete before that work
   exists (SA-0MXN5Y46N007SN78).

   `test-failure`-tagged children (triage incident fixes) are excluded from the
   comparison and listed in `result["review"]["excluded_children"]`; tag-less
   children stay gated. Reads are table-first with prose fallback; table-backed
   rows match by row identity and `met` parent rows never count as gaps. Detail:
   [reference — AC coverage](../../docs/dev/plan-skill-reference.md#ac-coverage-review-triage-generated-children-are-excluded).

7. Update work items (agent)

   - **Guard:** assert `StatusLifecycle.require_claimed(<work-item-id>)` before any mutation; on resume, `ensure_claimed` first.
   - **Code Root declaration carried forward and validated:** a rewrite must not
     drop the item's `## Code Root` declaration, and the declared checkout must
     still exist and be a git working-tree root before the item is marked
     `plan_complete`. An unusable declaration is an Open Question, never a silent
     drop; a rewrite declaring a *different* checkout is a `conflict` to raise,
     not to merge. The convention (form, when it is asked, the reasons, the
     single reader) is stated once in the
     [interview reference](../../docs/dev/interview-skill-reference.md#code-root-declaration-cross-repo-items)
     — referenced, not restated:

     ```bash
     python3 ./plan_helpers.py carry-code-root <work-item-id> --description-file <rewritten-description>
     python3 ./plan_helpers.py code-root <work-item-id>
     ```
   - **Test-first creation**: create test/verification items before implementation items.
   - **Declare parent-AC coverage in every child of a parent with acceptance
     criteria:** the child's description must carry the bold marker line
     `**Covers parent AC:** <positions>` naming the 1-based parent AC positions
     that child implements. Positions come from the parent's **reviewed AC
     order** — the order `run_coverage_review()` reports as `parent_acs`: the
     `wl ac show <work-item-id> --json` table order when the store is
     migrated, the `## Acceptance Criteria` prose order otherwise. Use the
     exact line form/grammar from the
     [AC coverage marker contract](../../docs/dev/ac-coverage-marker-contract.md)
     (the reader `../shared/tree_coverage.py::parse_parent_ac_markers()` parses
     it — no new field, no second spelling). A child of a parent with **no**
     acceptance criteria has nothing to declare: omit the marker line entirely,
     never write an empty marker. Re-planning a child that already declares its
     positions keeps them unchanged — never duplicate the marker line or churn
     positions.
   - **Child description template** — every feature child of a parent with ACs
     starts with the marker line before its summary and acceptance criteria:

     ```markdown
     **Covers parent AC:** 1, 4, 6

     <Feature summary>

     ## Acceptance Criteria
     - <measurable criterion>
     ```

   - Create each child with that description in the parent item's owning store
     (`--worklog-dir <owning>/.worklog`):
     `wl create --worklog-dir <owning>/.worklog --title "<Short Title>" --description "<Full description>" --parent <work-item-id> --priority P2 --stage intake_complete --json`
   - **Ownership:** a work item is created in the repository [whose code its
     acceptance criteria will change](../../docs/dev/work-item-ownership.md);
     a child created under `--parent` inherits the parent item's repository.
     Resolve the owning store with the shared
     [`resolve_creation_target`](../shared/work_item_ownership.py) helper
     (passing `parent_id`) and record `discovered-from:<origin-id>` on an item
     discovered in another repository's work; never create in the discovering
     repository. Procedure:
     [work-item-ownership.md](../../docs/dev/work-item-ownership.md).
   - Add dependency edges: `wl dep add <DependentId> <PrereqId>` (implementation depends on its test-authoring item).
   - Idempotent: reuse a child with the same canonical name.

   Do **not** advance the stage here. The "Planning Complete" comment and the
   `plan_complete` advance happen in Finishing, after effort/risk (step 8) and
   its pre-completion guard (step 8.1) have passed.

8. Calculate Effort and Risk (agent responsibility; **mandatory — cannot skip**)

   This step is **mandatory** — every planning session **must** produce effort
   and risk estimates before the plan is marked complete. **Skipping this step
   is a defect.**

   **Why this step matters:** the plan-approval-gate (step 4) and downstream
   dispatch logic rely on effort and risk values being present. Without them,
   producers receive unnecessary approval requests for small/low-risk items,
   creating workflow friction.

   - **Run the effort-and-risk evaluation**:
     ```bash
     python3 ./plan_helpers.py check-effort-risk <work-item-id>
     ```
     This calls the `effort_and_risk` skill and writes the result to the work
     item. Confirm the output contains valid `effort.tshirt` and `risk.level`
     values.
   - **Verify the estimates** are reasonable for the scope of work planned.
     If they seem wrong, re-run the check or manually set via `wl update
     --effort <value> --risk <value>` with a comment explaining the override.
   - **Consequence of skipping:** if you omit this step, the work item will
     lack effort/risk estimates. The plan-approval-gate will default to
     requesting producer approval (conservative default), and downstream
     dispatch logic cannot prioritise or schedule the item correctly.

8.1. Pre-completion guard (mandatory — verify before finishing)

   Before running the **Finishing** step, verify that effort and risk are
   present on the work item. This guard catches accidental skips of step 8.

   - Run:
     ```bash
     python3 ./plan_helpers.py check-effort-risk <work-item-id>
     ```
   - **If the output contains an `error` key** or is missing both `effort.tshirt`
     and `risk.level` → step 8 was not completed successfully. **Do not
     finish.** Return to step 8, run the check again, and resolve the failure.
   - For a childless leaf item the check returns the item's own stored
     `effort`/`risk` labels when both are present (including values written by
     the step-8 manual override above), so a leaf item with a stored estimate
     passes this guard. A leaf item with no stored labels still returns an
     `error` key: set the estimate via `wl update <id> --effort <value> --risk
     <value>` with an explanatory comment, then re-run the check.
   - **Only when the output contains valid `effort.tshirt` and `risk.level`**
     may you proceed to the Finishing step.
   - This guard is non-negotiable: a plan without effort/risk estimates is
     incomplete regardless of how well-received the feature decomposition was.

## Traceability & idempotence

- Re-running must not create duplicate children or plan blocks.
- If changes are made, include a "Plan: changelog" block in the parent summarising actions and timestamps (work-item traceability, **not** the ship-managed `CHANGELOG.md`).

## Editing rules & safety

- Preserve author intent; when uncertain, create an Open Question entry rather than assuming.
- Keep changes minimal and conservative. Respect `.gitignore`.
- **Worklog validation**: `feature` or `task` work items must include a `## Acceptance Criteria` section.
- **Acceptance criteria source**: read table-first with `wl ac show <work-item-id> --json`
  from the worklog `acceptance_criteria` table; each row has `id`, `text`,
  `position`, `status` — cite by stable `id`/status, not a prose checklist.
  **Fallback:** a store without `wl doctor upgrade` has no `wl ac`; the shared
  reader `../shared/tree_coverage.py::fetch_acceptance_criteria` then reads the
  `## Acceptance Criteria` prose and marks rows `source="prose"` rather than
  `source="table"`. **AC status is advisory** — no skill gates closure on AC status;
  `unmet` is a hint, not the completion test. Detail:
  [reference — AC source](../../docs/dev/plan-skill-reference.md#acceptance-criteria-source-the-ac-table).
- **AC list formats** (prose fallback / AC coverage review): markers are
  `- `, `+ `, `1. ` and `1) ` (`*` is not recognised); deeper-indented markers are
  nested detail and wrapped lines join their AC. A section parsing to zero ACs
  fails coverage closed (`stop`). See `../shared/tests/test_tree_coverage.py`.
- **JSON parsing**: `wl ... --json` output may be an object or an array; handle both shapes.
- If any automated step fails or is ambiguous, surface an Open Question and pause for guidance.

## 8. Finishing (final step only)

All planning work is complete and step 8.1 has passed. The stage advance is the
**last** work-item mutation of the session, so record the plan comment first:

- Run the Code Root gate — `python3 ./plan_helpers.py code-root <work-item-id>`;
  an `open_question` verdict blocks the advance (record it as an Open Question
  and stop). See the
  [interview reference](../../docs/dev/interview-skill-reference.md#code-root-declaration-cross-repo-items).
- `wl comment add <work-item-id> --actor <agent> --comment "Planning Complete. <Summary>" --json`
- then advance: `StatusLifecycle.update_status(<work-item-id>, "open", stage="plan_complete")`
- `wl sync` (not a work-item mutation).
- Display the item with `wl show <work-item-id>` (not `--json`).
- End with: "This completes the Plan process for <work-item-id>".

## Bundled Resources

- [Tool output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.
- `plan_helpers.py` — shared autoplan module; CLI `plan-if-needed`, `check-effort-risk`, `plan-approval-gate`, `code-root`, `carry-code-root`; importable. Full import list: [reference](../../docs/dev/plan-skill-reference.md#plan_helperspy--full-import-list).

## Appendix: Clarifying questions & answers (must include)

Every planning session must produce an auditable Appendix appended to the parent
work item. Per entry: exact question; answer, party and evidence (work-item id,
file path, PR link); prior answers if changed; 1-6 sentence discussion summary.
Idempotent (append revisions, never duplicates); label open questions "OPEN
QUESTION" with context and recipient; redact secrets; keep entries linkable. Full
contract and example: [reference — Appendix](../../docs/dev/plan-skill-reference.md#appendix-clarifying-questions--answers-must-include).

## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name plan --headline "<1-3 sentence headline summary>" --ac "Plan decomposition complete — features and implementation tasks defined | wl show --children | met" --ac "Child work items created in test-first dependency order | wl dep list | met" --ac "Six automated review stages completed | stage outputs recorded | met" --ac "Acceptance-criteria coverage verified | tree_coverage review | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```
