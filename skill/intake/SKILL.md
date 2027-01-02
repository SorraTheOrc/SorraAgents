---
name: intake
description: "Create an intake brief via interview-driven requirements gathering. Use when preparing a work item (Workflow step 1)."
agent: build
---

# Intake Skill

## Invocation (canonical)

Resolve the skill directory via the **`skill_path` tool** (never the project
repo, which does not and must not contain copies of skill scripts):

```bash
python3 $(skill_path intake)/scripts/intake.py <work-item-id>
```

`$(skill_path <name>)` is the canonical runtime resolution for skill
locations (the `<name>/` folder under the global install at
`~/.pi/agent/skills`, or under this repo's `skill/` tree) — resolve it first
with the `skill_path` tool, then invoke the script with the **absolute**
path; never run `./scripts/...` relative to the project repo.

---

You are authoring a new Worklog work item for a feature or bug fix, following an interview-driven approach to gather requirements, constraints, Acceptance Criteria (synonym: Success Criteria), and related work — ensuring sufficient detail for a developer to complete the work.

> **Tool output:** follow the shared [tool-output budget](../shared/tool-output-budget.md) — `jq` over `cat`, ~10 KB per result.

## Inputs

- `$1` — The work-item-id (`<prefix>-<hash>`). If valid, fetch and use it; if missing/invalid, treat `$ARGUMENTS` as seed intent and create a new item as needed; if the user meant an existing item, ask for a valid id.
- `$ARGUMENTS` — Optional freeform arguments after `<work-item-id>`.

## Results and Outputs

A 1–2 sentence headline summary of the intake brief plus the new or updated
work item. Rerunning `/skill:intake` reuses existing items (idempotent).

## Hard requirements

- **Never copy skill scripts between repositories.** Scripts resolve shared
  libraries from the canonical global skills location (`~/.pi/agent/skills`,
  per-skill via `$(skill_path <name>)`). If a script reports a missing shared
  module, reinstall via `scripts/install_pi.sh` or invoke the skill from its
  canonical location — never copy/paste script files into another project.
- Do not create a work item for this intake process itself.
- Follow the shared [interview conduct contract](../interview/SKILL.md) for
  all interview behaviour (question volume, multiple-choice preference,
  explicit preferred option, routine-vs-genuine-handoff distinction, Appendix
  recording).
- All work-item descriptions and comments **must be written in Markdown**.
- The goal is sufficient detail for a clear work item — not an exhaustive spec.
- Do not include procedural next steps (e.g., "Proceed to planning") in the brief; progression is handled by stage transitions.

## Status Lifecycle

All status transitions go through the shared `StatusLifecycle` context manager
(from `../shared/status_lifecycle.py`) — never ad-hoc `wl update --status`. The
canonical CLI is `$(skill_path intake)/scripts/intake.py`:

- **Claim** (before any other step): `start <work-item-id> --assignee "<AGENT>"` — sets `status=in_progress`, prevents concurrent claims.
- **Auto-complete** (skip full intake for sufficiently defined items): `auto-complete <work-item-id>`.
- **Finish**: `finish <work-item-id> [--description-file <path>]`. When
  applying a draft to a refactor-created item (`Refactor` tag or existing
  markers), the item's `Refactor-Finding-Key:`, `Refactor-Fingerprint:`
  and `Refactor-Affected-Lines:` lines are carried into the new
  description below its leading heading — preserve, never synthesise. If
  markers are lost anyway, the refactor duplicate guard's legacy fallback
  still matches the rewritten item by its reconstructed identity (SA-0MWLLKNJU0015592).
- **Autoplan pre-check** (closing step): `autoplan <work-item-id>`.
- **Abort** (release on failure): `abort <work-item-id>` (resets `status=open` and clears the assignee).

Every terminal outcome releases the assignee (`assignee=""`), so a finished or
released item is never left on a scheduling hold — see the
[assignee-release invariant](../../AGENTS_GLOBAL.md#assignee-release-invariant)
(canonical wording; cross-referenced, not restated).

**Advance-last rule.** The terminal stage advance is the **last** work-item
mutation of the session — nothing (no comment, no estimate) follows it. The
autoplan pre-check posts its decision comment **before** its terminal advance
(step 11), and step 12 Finishing advances only after the coverage gate, the
description update and effort/risk.

**`intake_complete` means "brief complete".** It is the precondition for the
effort_and_risk estimator (SA-0MMRKK51Y17XTWH6) — the brief, the effort/risk
estimate and the autoplan pre-check are done and the item is ready for
planning — **not** a completion claim (audit finding 5).

**`startOn` is not a parking mechanism.** A session must not set `startOn`
except for a real, time-based dependency (an external dated event, a
release/maintenance window, or a dependent system's availability), and must
record its clearing condition (`startOn clearing condition: <text>`) in a
comment when it does; clear it the moment the condition is met. For a
sequencing dependency use `wl dep` / `--parent`, not `startOn`. See
[startOn: real time-based dependencies only](../../AGENTS_GLOBAL.md#starton-real-time-based-dependencies-only).

**Invariant: actively worked => `in_progress`.** No `wl` mutation while
`status: open`. Guard with `StatusLifecycle.require_claimed(<id>)`; on in-session
resume re-claim idempotently via `StatusLifecycle.ensure_claimed(<id>)`. Release
to `open` only at true handoff, completion, or error/abort.

## Worklog resolution

`intake.py` routes every `wl` call through the shared `run_wl` helper, which
injects `--worklog-dir` (explicit flag → prefix-to-sibling scan → cwd chain →
`wl` cwd default). Full detail:
[docs/dev/intake-skill-reference.md](../../docs/dev/intake-skill-reference.md)
and `docs/dev/worklog-sync.md`.

## Process (must follow)

### 0. Claim the work item

- **Before any other step**, claim the work item:
  ```bash
  python3 $(skill_path intake)/scripts/intake.py start <work-item-id> --assignee Intake
  ```
  This must happen before any evaluation, context gathering, or preflight checks.

### 0b. Per-child intake pass (when children exist)

If the work item already has children, run intake on each child before proceeding:

- Run `wl list --parent <work-item-id> --json` to fetch existing children (`wl show --children` returns the full descendant set, not direct children).
- Order children by dependency edges using `wl dep list <id> --json` (topological order, ties broken by listed order).
- For each child, run the intake process on it (steps 1–11, recursing if the child has its own children).
- Apply the shared AC-coverage review (`apply_coverage_review`, step 9) across existing children before continuing.
- Idempotence: re-running must not create duplicate children or duplicate comments.

### 1. Evaluate whether intake is required (agent responsibility)

Run a lightweight evaluation to decide whether the item is well-defined enough to skip the interview/draft. Conservative, idempotent heuristics: `stage` already `intake_complete` or later → skip; description has a clear one-line headline + an "## Acceptance Criteria" section (1–3 measurable bullets) + concise implementation notes (≤~200 words) → well-defined; small item (`task`/`bug`, not `epic`) with explicit ACs + minimal implementation sketch → prefer to complete; parent/child relationships already express the context → consider skipping.

If intake is not needed:

```bash
python3 $(skill_path intake)/scripts/intake.py auto-complete <work-item-id>
wl comment add <work-item-id> "Intake auto-complete: work item appears sufficiently defined (ACs present / small task)." --actor Map --json   # optional
```

If uncertain, use the normal intake process (no auto-complete on borderline evidence).

### 2. Gather context (agent responsibility)

- Derive 2–6 keywords from `<seed-context>` and user input; search work items (`wl search <keywords> --json`) and the repo (ignore `node_modules`, `.git`, `.`-prefixed folders).
- **Duplicate-work detection:** search first (see procedure below), compare ACs against each candidate, and note that the check was performed.
- Output labelled lists — "Potentially related docs" (paths) and "Potentially related work items" (titles + IDs) — and summarize each.

**Duplicate-work detection procedure:** search (`wl search <keywords> --json`,
3–6 keywords; also `wl list --status completed --json`), read each candidate's
description and ACs, then compare. Fully satisfied → close as duplicate via the
ContextHub canonical duplicate-closure primitive (`WL-0MY632WG50089I1A`), which
soft-deletes the duplicate with a `deleteReason` naming the canonical id and
keeps the canonical item untouched — **pending** until the primitive lands, the
documented fallback is `wl close <id> --reason "Duplicate of
<existing-item-id>: work already completed"`; see the [canonical
duplicate-closure guidance](../../docs/dev/intake-skill-reference.md#canonical-duplicate-closure).
Partial overlap → rewrite to the gaps and link as related work. No overlap →
note the check and proceed. Idempotent: never re-close/re-rewrite a closed item.

### 3. Work Item prep (agent responsibility)

- If `<work-item-id>` was provided: review `issueType`; update if it doesn't match: `wl update <work-item-id> --issue-type <correct-type> --json`.
- If no id was provided: extract a working title, infer the issue type (guide below), determine the owning repository first, and create the item in **that** repository's worklog (`--worklog-dir <owning>/.worklog`). A work item is created in the repository [whose code its acceptance criteria will change](../../docs/dev/work-item-ownership.md); an item discovered in another repository's work is filed there with `discovered-from:<origin-id>` recorded, never in the discovering repository. Resolve the owning store with the shared [`resolve_creation_target`](../shared/work_item_ownership.py) helper; a child created under `--parent` inherits the parent item's repository. Procedure: [work-item-ownership.md](../../docs/dev/work-item-ownership.md).
  ```bash
  wl create --worklog-dir <owning>/.worklog --stage idea --status in_progress --title "<title>" --description "<seed-context>" --issue-type <type> --assignee Intake --json
  ```
  (Creation is not a status transition — the initial status is set at creation.) Remember the returned id.

**Issue type decision guide** — infer the `issueType` from the seed intent:

- `bug` — currently **incorrect/broken**; the change corrects wrong behavior (not net-new capability).
- `feature` — **adds new capability** that did not exist before (not merely fixing broken).
- `chore` — **does not change code behavior** (config, CI, docs, deps, formatting).
- `task` — general-purpose (tests, refactoring, investigation, benchmarking).
- `epic` — **large scope** needing decomposition into subtasks.

**Decision procedure** — broken/incorrect? → `bug`; net-new behavior? →
`feature`; no code-behavior change (docs/CI/deps/formatting)? → `chore`;
general-purpose? → `task`; large enough for subtasks? → `epic`. Full table:
[docs/dev/intake-skill-reference.md](../../docs/dev/intake-skill-reference.md).

**Priority classification guide** — assign `priority` only when the operator has
not supplied one explicitly. Default `medium`; escalate to `critical` for
security/data-loss/broken-build/blocking-the-release, `high` for major
features/important bugs/blocking-other-work, and `low` for polish/nice-to-have.
Operator-specified priority always takes precedence (classification is a
fallback only). Full table and decision procedure:
[docs/dev/intake-skill-reference.md](../../docs/dev/intake-skill-reference.md).

### 4. Interview

Follow the shared [interview conduct contract](../interview/SKILL.md) for all
interview behaviour — question volume (≤ 3 high-signal questions per round),
multiple-choice preferred with freeform allowed, the explicit preferred-option
recommendation rule, the **routine-vs-genuine-handoff distinction**, and
idempotent Appendix recording of questions/answers.

**Producer-review handoff:** defer to the shared contract's routine-vs-handoff
rule — a routine question is recorded in the Appendix and intake continues;
only a genuine producer decision calls `wl reviewed <work-item-id> true` and
stops (`false` releases the hold once answered).

**Cross-repo delivery checkout (conditional, one question).** When the item's
Key Files cannot exist in the worklog checkout, ask which repository delivers
the work and record the answer as the `## Code Root` section. An in-repo item is
asked nothing and gains no section. The convention (when it is asked, the form,
the plan-side carry-forward and validation, the single reader) is stated once in
the [interview reference](../../docs/dev/interview-skill-reference.md#code-root-declaration-cross-repo-items)
— referenced, not restated. The verdict and the write are one command:

```bash
# Verdict only — never writes; reports whether the question is needed
python3 $(skill_path intake)/scripts/intake.py code-root <work-item-id> --worklog-checkout <worklog-checkout>

# Record the answer
python3 $(skill_path intake)/scripts/intake.py code-root <work-item-id> --path <absolute-delivery-checkout>
```

**Intake-specific interview inputs:** Skip the interview when the seed context
suffices. Otherwise gather enough to draft user stories, ACs and related work
(not a complete spec) — do not ask questions answerable by repo search. Per
feature capture the user/stakeholder, the problem, and the measurable outcome.

### 5. Draft intake brief (agent responsibility)

- Write a brief to `.worklog/tmp/intake-draft-<title>-<work-item-id>.md` with: **Problem statement** (1–2 sentences), **Users** (with example user stories), **Acceptance Criteria** (3–5 measurable bullets), **Impact** (published as a `## Impact` section: one sentence describing the user-experience impact — optional but recommended at intake, required when the item is completed), **Constraints**, **Existing state**, **Desired change**, **Key Files (predicted)** (published as a `**Key Files:**` section; e.g. ``- `path/to/file.py` — Needs new function for X feature``), **Related work**.
- **Acceptance criteria source:** read the worklog `acceptance_criteria` table
  with `wl ac show <work-item-id> --json` and cite criteria by their stable
  `id` and per-criterion status. **Fallback:** a store that has not run
  `wl doctor upgrade` has no `wl ac`; when the command fails or returns no rows,
  `../shared/tree_coverage.py::fetch_acceptance_criteria` reads the
  `## Acceptance Criteria` prose instead, marking rows `source="table"` or
  `source="prose"`. **AC status is advisory**: no skill gates closure on AC status
  — back-filled `unmet` rows are a progress hint, not the completion test. The
  prose reader recognises `- `, `+ `, `1. ` and `1) ` markers (not `* `); an AC
  section that parses to zero ACs fails the coverage review closed. Detail:
  `../shared/tree_coverage.py::extract_acceptance_criteria` and
  `../shared/tests/test_tree_coverage.py`.
- Present the draft and invite feedback; incorporate edits but don't block for approval — proceed automatically to the review stages.

### 6. Five mini-review stages (agent responsibility; must follow)

Run five conservative review iterations on the draft brief; ask a clarifying
question first if a change could alter intent. Announce after each stage
("Finished <type> review: <changes>" / "no changes needed").

1. **Completeness** — Problem, ACs, Constraints present and actionable.
2. **Capture fidelity** — User answers accurately/neutrally represented.
3. **Related-work & traceability** — Related docs/work items correctly referenced.
4. **Risks & assumptions** — Add risks, mitigations, failure modes, assumptions; include a scope-creep risk (extra opportunities become linked work items, not scope).
5. **Polish & handoff** — Tighten language, copy-paste-ready commands, final 1–2 sentence headline.

### 7. Call the find_related skill

Collect related work via `/skill:find-related <work-item-id>`; add a report to the work item description.

### 8. Review the new issue in project context

- Adding dependencies: `wl comment add <work-item-id> --comment "Blocks:<blocked-id>" --json` / `wl comment add <work-item-id> --comment "Blocked-by:<blocking-id>" --json`
- Adjusting priority: `wl update <work-item-id> --priority <level> --json`

### 9. Update the work item and verify coverage

Write the final draft to the work item description:

```bash
python3 $(skill_path intake)/scripts/intake.py finish <work-item-id> --description-file .worklog/tmp/intake-draft-<title>-<work-item-id>.md
```

**AC coverage verification (agent-run, separate from `intake.py`):** After
updating the description, run the AC coverage review yourself — `intake.py
finish` only applies the description file and advances the stage; it does
**not** call `apply_coverage_review` (audit finding 10). It is a **verdict-only gate** and never advances the stage
(there is no `target_stage`, no `advanced` key); the stage advance is deferred
to the **last** work-item mutation of the session (step 12 Finishing), after
effort/risk and the autoplan pre-check. Both sides are read through
`fetch_acceptance_criteria` (table first, prose fallback); table-backed criteria
are matched by row identity, and a parent `met` row never counts as a gap
(status is advisory — it can only remove a gap, never gate closure):

```python
from skill.shared.tree_coverage import apply_coverage_review
result = apply_coverage_review(<work-item-id>)
```

`result["action"]` in (`"proceed"`, `"auto_close"`) → coverage is complete;
continue to step 10. `result["action"] == "stop"` → **do NOT advance**; the item
is left `open` with a conflict comment (SA-0MXN5Y46N007SN78).

### 10. Calculate Effort and Risk (agent responsibility; must follow)

Call the effort_and_risk skill on the new or updated work item (see
`../effort-and-risk/SKILL.md`):

```bash
python3 $(skill_path effort-and-risk)/scripts/orchestrate_estimate.py <work-item-id>
```

### 11. Autoplan pre-check (must follow; after the estimate, before finishing)

Decide whether this item needs a separate `/skill:plan` session via the plan
skill's canonical helper — **never** re-derive the thresholds:

```bash
python3 $(skill_path intake)/scripts/intake.py autoplan <work-item-id>
```

Outcomes (JSON `action`): `advanced` (helper returned `skip` — effort Extra
Small/Small **and** risk Low) advances to `plan_complete` with `status=open`,
releases the assignee and records the decision; do **not** run `/skill:plan`.
`unchanged` (plan/error/unknown) leaves the stage untouched for the Finishing
advance so planning runs — the **fail-safe** path. `no_op` (already
`plan_complete` or later) writes nothing, so re-runs never regress or duplicate.
Safe to re-run at any time.

**Ordering (advance last):** on the `skip` path the decision comment is posted
**before** the terminal `plan_complete` advance, so the advance is the last
`wl` mutation of the autoplan flow; a re-run after a failed advance retries it
without duplicating the comment (SA-0MXN5YBS900141B0).

### 12. Finishing (must do as the final step only)

- If the autoplan pre-check returned `unchanged` (planning is required), advance
the stage now — this is the session's **last** work-item mutation, after the
coverage gate, the description update and effort/risk:
  `StatusLifecycle.update_status(<work-item-id>, "open", stage="intake_complete")`

  `intake_complete` means **brief complete** — the precondition for the
  effort_and_risk estimator (SA-0MMRKK51Y17XTWH6), not a completion claim
  (audit finding 5). Nothing may mutate the item after this advance ("advance
  last").
- `wl sync` to sync changes. On a repo with **no commits yet** `wl sync` fails (unborn HEAD) — create an initial commit (`git commit --allow-empty -m "chore: initial"`) or use `wl sync --no-push`. See `docs/dev/worklog-sync.md`.
- `wl show <work-item-id>` (not `--json`); remove the temp draft file.
- Output a structured summary (`# Objective`, `# Acceptance Criteria`, `# Effort and Risk`; full template in [docs/dev/intake-skill-reference.md](../../docs/dev/intake-skill-reference.md)). The AC list always includes at least one testing/validation criterion; "All related documentation is updated..."; and "Full project test suite must pass with the new changes." CHANGELOG.md is **excluded** (managed by the ship release pipeline); do not include CI/CD pipeline tests.
- Finish with "This completes the Intake process for <work-item-id> <work-item-title>"

### 13. Error/abort handling

If the intake process fails or is interrupted before completion:

```bash
python3 $(skill_path intake)/scripts/intake.py abort <work-item-id>
```

This resets `status=open` **and clears the assignee**, releasing the item
for other agents.

## Traceability & idempotence

- All work item updates or creations must be idempotent: rerunning `/skill:intake` must not create duplicate links or clarifying-question entries.

## Editing rules & safety

- Preserve author intent; if uncertain, add a clarifying question instead of assuming.
- Keep edits minimal and conservative. Respect `.gitignore` and other ignore rules when searching the repo.
- If any automated step fails or is ambiguous, surface an explicit Open Question and pause for guidance.

## Appendix: Clarifying questions & answers (must include)

Every interview-driven intake must produce the auditable Appendix defined by
the shared [interview conduct contract](../interview/SKILL.md) (§ 5): append it
to the final draft file AND the work item description (`wl update
--description-file`). Idempotent (update records, never duplicate), privacy-safe
(redact secrets), and traceable (`related-to:` or file-path links).


## Final step: standardized end-of-session report

Render the canonical report from [skill boilerplate](../shared/skill-boilerplate.md#standardized-end-of-session-report); `--ac` records the skill session's own deliverables (not feature ACs) — paste it verbatim into your final response, then close with `<work-item-id>: <one-line summary>`, followed by `</end_session>` on its own line as the very last line — nothing after it.

```bash
python3 $(skill_path report)/scripts/render_report.py <work-item-id> --skill-name intake --headline "<1-3 sentence headline summary>" --ac "Intake brief drafted — problem statement, users, ACs, constraints, key files | Brief file present | met" --ac "Acceptance criteria defined — testable and measurable | Brief reviewed | met" --ac "Effort and risk assessed — size and risk estimate recorded | Effort/risk report present | met" --ac "Related work gathered — find-related report collected | Related work comment present | met" [--producer-actions "<blocking, current-stage actions only; omit for 'None needed'>"] [--notes "<freeform context/caveats/assumptions>"] [--next-action <review|plan|implement|...>]
```

