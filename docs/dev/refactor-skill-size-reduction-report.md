# Refactor SKILL.md size-reduction report

Work item: SA-0MWY53QKY0059DLX (child of SA-0MWXB2WIY007JGC5, "Review all
SKILL.md files").

This report records the 2026-12 reduction of `skill/refactor/SKILL.md` from a
21.8 KB implementation brief to a 12.2 KB agent-facing operational brief, with
the deep detail relocated to `docs/dev/refactor-skill-reference.md`, and the
evidence that no functional instruction was lost.

## Result

| Metric | Before | After | Change |
|---|---|---|---|
| Size | 21,821 bytes | 12,249 bytes | −43.9 % |
| Lines | 478 | 176 | −63.2 % |
| Work-item ID references (`[A-Z]{2,6}-\d[0-9A-Z]{8,}`) | 0 | 0 | already clean |
| Backticked CLI flags documented | 7 (`--no-llm`, `--no-linter`, `--dry-run`, `--json`, `--parent-branch`, `--config`, `--no-sync`) | 7 (SKILL.md) | none lost |
| Smell-type rows in the detection table | 11 (F401, F841, E302, C901 + 7 LLM types) | 11 (SKILL.md, verbatim) | none lost |

The 14 KB target is met with ~1.7 KB margin, and the reduction far exceeds the
required 20 %.

## Where the detail went

`docs/dev/refactor-skill-reference.md` is the new canonical home for the
relocated deep detail. The brief now keeps the operational rule and links to
the reference sections that carry the full detail:

| SKILL.md section | Treatment |
|---|---|
| Scan scope | Condensed to the exclusion groups, the `git check-ignore` batching and the 5-step precedence list; the full exclusion table, gitignore semantics and precedence contract remain in the reference. |
| Worklog sync | Condensed to the lock-aware/non-fatal/`--no-sync` contract; full failure modes remain in the reference. |
| Status Management | Condensed to the `in_progress`-on-entry, `restore_on_exit=True` rationale and `--dry-run` skip; the reference keeps the same contract with rationale. |
| Invocation (duplicated) | The second copy under "Usage" was merged into the single Invocation section (both tables were identical). |
| Output | Condensed to the report heading, `projectName` resolution and `--json`/`--dry-run` behaviour; reference keeps the same contract. |
| Configuration / Path filters | Flags table and `.refactor.json` example kept; glob-form semantics condensed with the full detail in the reference. |
| Finding identity and dedupe | Condensed to one summary + five bullets (identity, duplicate prevention, repeats, re-verification sweep, consolidation, twin suppression); the full identity definition, marker specifications, re-verify classifier table, safety rules and both tools' contracts remain verbatim in the reference. |
| REFACTOR comments | Kept the format and per-file-type delimiters (also carried in the reference). |
| Error handling | Condensed to one line; the five failure modes remain in the reference. |
| Architecture tree | Compacted to a single-line-per-module tree. |

## Evidence that no functional instruction was lost

1. **CLI flag inventory.** Every `--flag` documented in the old SKILL.md (7)
   still appears in the new SKILL.md's flag table — none moved out.
2. **Smell-type inventory.** All 11 smell rows (F401, F841, E302, C901,
   `unused_function`, `magic_number`, `god_class`, `feature_envy`,
   `shotgun_surgery`, `scene-gym divergence`, `inappropriate_intimacy`) are
   preserved verbatim, including the scene-gym divergence anti-pattern
   cross-reference to `test-writing-guidelines.md`.
3. **Relocation, not deletion.** Every section that was trimmed is carried in
   full by `docs/dev/refactor-skill-reference.md` (scan scope + precedence,
   worklog sync, status management, invocation modes, output, path filters,
   finding identity + dedupe + re-verification + consolidation + twin
   suppression, REFACTOR comments, error handling), with the SKILL.md linking
   to it at `../../docs/dev/refactor-skill-reference.md`.
4. **Test-skill wiring kept.** The brief still references the test skill
   (`skill/test` via `../test/SKILL.md`), satisfying
   `tests/test_test_skill_wiring.py`.
5. **Skill-linter contract.** The final-step section remains ≤ 12 lines and
   references `../shared/skill-boilerplate.md`, satisfying
   `tests/test_skill_boilerplate_docs.py`; relative links resolve per
   `tests/test_skill_link_hygiene.py`.
6. **Work-item ID cleanup.** The SKILL.md contains zero
   `[A-Z]{2,6}-\d[0-9A-Z]{8,}` work-item references.
7. **Tool-output budget kept.** The Related Skills list still links
   `../shared/tool-output-budget.md`, satisfying
   `tests/test_tool_output_budget_docs.py::TestSkillInventoryReferences`.
8. **Full project suite.** The full suite runs at the dev-push integration
   gate (`run_tests.py --scope full` in the pre-push hook) and must stay
   green.

## Verification commands

```bash
python3 skill/test/scripts/run_tests.py --scope changed
# full suite enforced at the dev-push gate:
python3 skill/test/scripts/run_tests.py --scope full
```
