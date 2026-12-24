# Parent-AC coverage markers and the auto-close no-advance contract

A planned child of a work item can declare which of its parent's acceptance
criteria it covers with a bold marker line in its description. The AC coverage
review in [`skill/shared/tree_coverage.py`](../../skill/shared/tree_coverage.py)
trusts that declaration over fuzzy prose similarity, so a correct decomposition
proceeds instead of being "repaired" with generated `Close coverage gap:` stubs.

Related work item: `WL-0MXMRFD8G000J3NH` (child of `WL-0MXMHJ50U009D4KH`).

## Declaring coverage from a planned child

Put the marker line anywhere in the child's description:

```markdown
**Covers parent AC:** 1, 4, 6
```

The label is matched case-insensitively and tolerates an optional plural `ACs`
and an optional colon inside or after the bold span (`**Covers parent ACs:**`,
`**Covers parent AC**:`). Multiple marker lines in one description are
combined, and positions are de-duplicated into sorted order.

### Positions are 1-based in the reviewed parent order

Positions are **1-based indices into the parent's reviewed acceptance-criteria
order** — the same order `run_coverage_review()` reports as `parent_acs`:

- **Migrated store:** table rows from `wl ac show`, in table order.
- **Un-migrated store (prose fallback):** entries parsed from the
  `## Acceptance Criteria` section, in description order.

The marker therefore refers to the parent's reviewed position, not to a
worklog criterion id, and the same grammar works for both stores.

### Accepted token forms

| Form | Examples |
|---|---|
| Single positions | `1`, `4, 6` |
| Comma- or whitespace-separated lists | `1, 4, 6` or `1 4 6` |
| Optional `AC` prefix | `AC1`, `AC 4` |
| Inclusive numeric ranges (hyphen or en dash) | `1-3`, `1–3`, `1 - 3` |

### Out-of-range and unparseable tokens

`parse_parent_ac_markers(description, ac_count=...)` validates positions against
the parent's AC count; `run_coverage_review()` supplies that count. A bad token
is ignored with a `warnings` entry, while valid siblings in the same marker
still apply:

- a position below `1` or above `ac_count` is ignored as invalid/out-of-range;
- a range whose start is below `1` or greater than its end is ignored;
- an unparseable token is ignored.

A child with no marker yields empty `positions` and no `warnings`, keeping the
historical prose-similarity behaviour.

## What the review reports

`run_coverage_review()` surfaces the marker contract in its result:

- `marker_coverage`: per-child entries with `child_id`, the declared `positions`
  and any marker `warnings`, for the audit trail.
- `warnings`: marker diagnostics are also appended here, prefixed with the child
  id.
- `stub_children`: generated `coverage-stub` children, listed separately from
  real children and from triage-generated `excluded_children`.

Marker-declared positions are pre-seeded as covered before `compute_coverage()`,
so a fully marker-covered parent yields `recommendation == "proceed"` and
`apply_coverage_review()` returns `created_children == []`. When markers are
present, the review comment includes a `Marker coverage:` section naming each
child and its declared parent-AC positions; generated stubs are named under
`Generated coverage stubs (not planned work):`.

## `auto_close` no longer advances the parent (behaviour change for callers)

`apply_coverage_review()` is a **pure gate on every path**: it records its
verdict in the returned dict and the coverage comment, and performs **no stage
write**. Callers own the stage advance — and may advance only after a
`proceed`, never on `auto_close` until the generated stubs have been planned or
replaced.

- **`auto_close`:** creates one `coverage-stub`-tagged child per resolved gap,
  records a comment stating the generated stubs must be planned or replaced
  before the parent can advance, and leaves the parent's stage unchanged.
- **`stop`:** records unresolvable conflicts (including a stub-only child set or
  incomplete coverage with existing stubs) and leaves the item untouched; a
  re-run does not create duplicate stubs.
- **`proceed`:** reports full coverage and creates nothing; the caller still
  performs the stage advance itself.

The returned dict has `action`, `created_children`, `conflicts` and the raw
`review`; there is **no `advanced` key**. The earlier contract wording that
"`auto_close` returns `advanced: False`" is observed through the parent's stage
being unchanged (no `wl update`), not through a result field.

Generated stubs also carry the `coverage-stub` tag and are excluded from AC
comparison and from "all children terminal ⇒ advance parent" progress
accounting through the shared, status-independent `is_coverage_stub_child()`
predicate (mirroring `is_triage_generated_child()`).

## `implement.py` excludes coverage stubs from parent advancement

`skill/implement/scripts/implement.py` imports `is_coverage_stub_child()` and
`COVERAGE_STUB_EXCLUSION_REASON` from `skill/shared/tree_coverage.py` (single
source of truth) and treats a `coverage-stub` child as generated, non-planned
work (WL-0MXORV0IA003PTAU):

- `phase_parent` excludes coverage-stub children from the terminal-child
  accounting that drives "all children terminal ⇒ advance the parent";
- a parent whose only direct children are coverage stubs is never advanced
  (no stage write) — the stubs must be planned or replaced first;
- a parent whose real (non-stub) children are terminal still advances, and
  stubs neither hold it back nor satisfy its completion;
- the parent and drive reports name the excluded stubs separately under
  `stub_children` (the same shape as the review's `stub_children`: `id`,
  `title`, `reason`), and the parent summary comment lists them under
  "Generated coverage stubs (not planned work, excluded from advancement)";
- `_classify_child` returns `skip-coverage-stub` for a tagged stub and
  `_next_child_to_implement` never returns one or counts a terminal stub as a
  satisfied blocker. Stub identity is the tag, status-independent.

## Plan-skill authoring rule

The plan skill's authoring rule — write the marker when creating feature
children — lives in `skill/plan/SKILL.md` step 7 (Update work items): every
child of a parent with acceptance criteria carries the marker line, with
positions taken from the parent's reviewed AC order (`run_coverage_review()`'s
`parent_acs`: the `wl ac show` table order when migrated, prose order
otherwise); a child of a parent with no ACs omits the marker; re-planning
keeps an existing child's marker positions unchanged. The rule and the child
description template are pinned by
`skill/plan/tests/test_plan_ac_marker_rule.py` (SA-0MXO84YZW002WS4M, scoped to
the plan-skill writer half — the `implement.py` consumer half landed with
WL-0MXORV0IA003PTAU). The reader half and the marker contract are delivered in
`skill/shared/tree_coverage.py`.

## Live verification on `WL-0MXM21EC800532WG`

The live capture of the parent's six feature children predates the writer
rule, so it carries no marker line; a read-only re-run of `run_coverage_review()`
on that marker-less state returns `stop` with no generated stubs and no stage
write — inert, never the pre-fix eight `Close coverage gap:` stubs. With the
markers the writer rule now requires (a fixture replay of the live ACs and six
children in
`skill/shared/tests/test_tree_coverage.py::TestReplayWL0MXM21EC800532WG`, and
the plan-skill writer test
`skill/plan/tests/test_plan_ac_marker_rule.py`), the same review returns
`proceed` and `apply_coverage_review()` creates no children. Both the
marker-less and the marker-declared outcomes are pinned by that fixture-replay
test class.

## `CLI.md` check

Checked during this documentation slice: the ContextHub `CLI.md` documents the
`wl` CLI only and does **not** describe the coverage review's reported shape
(`marker_coverage`, `stub_children`, `warnings`); the SorraAgents checkout has
no `CLI.md`. No `CLI.md` update was required.

## Code references

- `parse_parent_ac_markers()` — marker grammar, position validation and warnings.
- `run_coverage_review()` — marker pre-seeding, `marker_coverage`,
  `stub_children` and the separate reporting in the review comment.
- `apply_coverage_review()` — pure-gate caller contract and `auto_close`
  no-advance behaviour.
- `is_coverage_stub_child()` — tag-based stub predicate for consumers.
- `skill/implement/scripts/implement.py` — parent-phase exclusion, stub-only
  no-advance and `stub_children` reporting.
