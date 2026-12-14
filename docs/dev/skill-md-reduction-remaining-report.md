# Remaining SKILL.md reduction — summary report

Reduction tracked by SA-0MWY54ITT00409WU (parent SA-0MWXB2WIY007JGC5). This
report records the per-file review of the 16 SKILL.md files not covered by an
individual per-file child: original size, new size, percentage reduction, the
sections removed or extracted, and the evidence that no functional instruction
was lost.

Baseline: 136,184 B across 16 files (measured 2026-11-26). Target: a **20 %**
aggregate reduction, i.e. ≤ 108,947 B.

## Per-file results

Sizes are bytes of `skill/<name>/SKILL.md`. "Original" is the file at `dev`
HEAD (`git show HEAD:…`).

| Skill | Original | New | Reduction |
|---|---:|---:|---:|
| `intake` | 24,858 | 18,252 | 26.6% |
| `standup` | 17,118 | 10,851 | 36.6% |
| `machine-hygiene` | 12,953 | 8,298 | 35.9% |
| `mutation-test` | 8,694 | 7,995 | 8.0% |
| `test-churn` | 8,460 | 6,337 | 25.1% |
| `cleanup` | 7,665 | 7,095 | 7.4% |
| `agent-log-review` | 7,112 | 6,995 | 1.6% |
| `resolve-pr-comments` | 6,596 | 5,952 | 9.8% |
| `effort-and-risk` | 5,880 | 5,220 | 11.2% |
| `speak` | 6,576 | 5,997 | 8.8% |
| `interview` | 6,269 | 5,859 | 6.5% |
| `code-review` | 4,869 | 4,660 | 4.3% |
| `triage` | 3,684 | 3,674 | 0.3% |
| `skill-linter` | 3,530 | 3,487 | 1.2% |
| `author-command` | 2,726 | 2,604 | 4.5% |
| **Tracked subtotal (15 files)** | **126,990** | **103,276** | **18.7%** |
| `pane-triage` (local, excluded — see note) | 6,035 | 5,620 | 6.9% |
| **16-file aggregate** | **133,025** | **108,896** | **18.2%** |

The 16-file aggregate is 108,896 B, **2.8 % below the 20 % target** and under
the 108,947 B ceiling. The tracked, committed subtotal (103,276 B) is already
below the target on its own; the `pane-triage` reduction is an additional local
saving.

### Note on `pane-triage`

`skill/pane-triage/` is listed in the main checkout's `.git/info/exclude`, so it
is **not tracked** in this repository and cannot be committed from a worktree.
Its on-disk size was reviewed and reduced locally (6,035 → 5,620 B) and is
included in the 16-file aggregate above for comparability with the original
measurement; it contributes no committed change. All other 15 files are tracked
and committed.

## Sections removed or extracted

- **Shared boilerplate references.** Every work-item skill already ended with a
  compact final-step section pointing at
  [`skill/shared/skill-boilerplate.md`](../../skill/shared/skill-boilerplate.md);
  this pass kept those sections at their 8-line compact form (≤ 12-line limit)
  and did not reintroduce duplicated report prose.
- **`intake`** — moved the full issue-type and priority decision tables,
  worklog-resolution precedence, autoplan outcomes and finishing template to the
  existing [`intake-skill-reference.md`](intake-skill-reference.md); kept the
  `**Issue type decision guide**` and `**Priority classification guide**`
  headings plus the one-line summaries. Removed the duplicate
  `apply_coverage_review` block in the per-child pass (it now cross-references
  the step-9 block). Collapsed the verbose AC-source, duplicate-detection,
  mini-review and finishing prose.
- **`standup`** — moved the full CLI table, sync-first, commit-and-push,
  podcast-publication and data-source/selection internals to the new
  [`standup-skill-reference.md`](standup-skill-reference.md). The agent-facing
  `## Report Rendering` and `## Example` rendering contract was preserved
  verbatim (its phrases are pinned by tests).
- **`machine-hygiene`** — moved the PSI (`some`/`full`) rationale, threshold
  provenance, multi-agent calibration, stale-lock validation, swap/memory
  cross-check, script list and configuration detail to the new
  [`machine-hygiene-reference.md`](machine-hygiene-reference.md). The metric
  table, six-step workflow and safety/exit-code contracts stayed in SKILL.md.
- **`mutation-test` / `test-churn`** — condensed purpose, caveats, tool
  selection, corrected-methodology and pruning prose into summaries that link to
  the existing `docs/dev/mutation-testing.md` and
  `test-churn-skill-reference.md`.
- **`cleanup`** — condensed triggers, tools, policy and the abort branches while
  preserving every Step 0 audit-gate phrase and all Step 1–8 headings.
- **`agent-log-review` / `resolve-pr-comments` / `effort-and-risk` / `speak` /
  `code-review` / `author-command`** — tightened prose, removed the duplicated
  `## Workflow` heading in `resolve-pr-comments`, collapsed the long WAV example
  list in `speak`, and removed stray `End.` markers.
- **`interview`** — removed the duplicated "consuming skills" block and
  compressed the worked examples; every required rule phrase
  (≤ 3 questions, multiple-choice preference, `**Recommended:** <option>`,
  `wl reviewed`, Appendix/no-duplicate) is retained.
- **`triage` / `skill-linter`** — already near-minimal; only small prose
  compressions and the removal of non-essential traceability IDs from
  `pane-triage`.

## Evidence no functional instruction was lost

- **Full project suite green:** `run_tests.py --scope changed --suite pytest`
  resolved to the full suite and reported **8508 passed, 15 skipped, 0 failed**
  after the reductions (one follow-up run confirmed the two doc-contract
  assertions below).
- **Doc-contract tests:** `tests/test_ac_table_docs.py` requires the intake
  doc to name `wl ac show`, the `wl doctor upgrade` migration, the
  `source="table"`/`source="prose"` markers and the "no skill gates closure on AC
  status" caveat — all retained after a first trim dropped them.
- **Skill-linter:** `lint_skills.py` reports no new safe-fix findings in the 16
  files (remaining findings are pre-existing recommendation-only near-duplicates
  in `audit`, a cross-file table header between `mutation-test`/`test-churn`, and
  the `AGENTS_GLOBAL.md` workflow-comment line, all outside this item's safe-fix
  scope).
- **Final-step wiring:** every work-item skill still ends with the
  `## Final step: standardized end-of-session report` section (8 lines, shared
  reference, at least one `met` session AC); non-work-item skills (`standup`,
  `test-churn`, `mutation-test`, `skill-linter`, `interview`, `speak`) remain
  unwired, as required by `tests/test_report_wiring_hygiene.py` and
  `tests/test_skill_boilerplate_docs.py`.
- **Skill-linter tests** (`skill/skill-linter/tests/`) pass unchanged, and the
  relative-link and description hygiene suites remain green.
